"""
Meta WhatsApp Cloud API (v25.0) Client & Multi-Tenant Ordering Bot State Machine
with Google Gemini Menu-Locked NLP Integration (Full Conversational Ordering).
Uses stdlib urllib.request so zero extra HTTP dependencies are required.
"""

from decimal import Decimal
import json
import logging
import re
import urllib.error
import urllib.request

from django.db.models import Count, Q

from menus.ai_parser import parse_message_with_gemini
from menus.models import MenuCategory, MenuItem, Order, WhatsAppConfig, WhatsAppSession
from menus.services.order_service import create_order, normalize_phone

logger = logging.getLogger(__name__)

RESET_TRIGGERS = {'hi', 'hello', 'hey', 'menu', 'start', '0', 'order', 'salam', 'assalam'}

STATE_IDLE = getattr(WhatsAppSession, 'STATE_IDLE', 'idle')
STATE_SELECTING_CATEGORY = getattr(WhatsAppSession, 'STATE_SELECTING_CATEGORY', 'selecting_category')
STATE_SELECTING_ITEM = getattr(WhatsAppSession, 'STATE_SELECTING_ITEM', 'selecting_item')
STATE_CART_REVIEW = getattr(WhatsAppSession, 'STATE_CART_REVIEW', 'cart_review')
STATE_SELECTING_ORDER_TYPE = getattr(WhatsAppSession, 'STATE_SELECTING_ORDER_TYPE', 'selecting_order_type')
STATE_AWAITING_ADDRESS = getattr(WhatsAppSession, 'STATE_AWAITING_ADDRESS', 'awaiting_address')

STATUS_AVAILABLE = getattr(MenuItem, 'STATUS_AVAILABLE', 'available')
TYPE_DELIVERY = getattr(Order, 'TYPE_DELIVERY', 'delivery')
TYPE_TAKEAWAY = getattr(Order, 'TYPE_TAKEAWAY', 'takeaway')
TYPE_DINE_IN = getattr(Order, 'TYPE_DINE_IN', 'dine_in')
SOURCE_WHATSAPP_BOT = getattr(Order, 'SOURCE_WHATSAPP_BOT', 'whatsapp_bot')


def _config_for_restaurant_greeting(
    text: str,
    phone_number_id: str | None = None,
) -> WhatsAppConfig | None:
    parts = text.strip().split(maxsplit=1)
    if len(parts) != 2 or parts[0].lower() not in {'hi', 'hello', 'hey'}:
        return None

    configs = WhatsAppConfig.objects.select_related('restaurant').filter(
        restaurant__slug__iexact=parts[1].strip(),
        is_enabled=True,
        phone_number_id__isnull=False,
    )
    if phone_number_id:
        configs = configs.filter(phone_number_id=phone_number_id)
    return configs.first()


def _recipient_id(raw_recipient: str) -> str:
    """Unwrap opaque user IDs; normalize conventional phone numbers."""
    raw_recipient = str(raw_recipient or '').strip()
    if raw_recipient.startswith('user:'):
        return raw_recipient[5:]
    return normalize_phone(raw_recipient)


def _post_graph_api(config: WhatsAppConfig, payload: dict) -> dict:
    """
    Executes an outbound HTTP POST to Meta Graph API messages endpoint.
    Sanitizes api_version and phone_id so brackets never trigger Invalid IPv6 URL.
    """
    if not config or not config.phone_number_id or not config.access_token:
        msg = 'Missing WhatsApp Phone Number ID or Access Token.'
        logger.warning(f'[WhatsApp API] Skipped send: {msg}')
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': msg}

    raw_ver = re.sub(r'[\[\]]', '', str(getattr(config, 'api_version', '') or 'v25.0').strip())
    api_version = raw_ver if (raw_ver.startswith('v') and len(raw_ver) <= 10) else 'v25.0'

    phone_id = re.sub(r'[^0-9]', '', str(config.phone_number_id or ''))
    if not phone_id:
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'Invalid WhatsApp Phone Number ID.'}

    graph_url = 'https://' + 'graph.facebook.com' + f'/{api_version}/{phone_id}/messages'

    body = json.dumps(payload).encode('utf-8')
    headers = {
        'Authorization': f'Bearer {config.access_token.strip()}',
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
            raw_err = exc.read().decode('utf-8')
            err_data = json.loads(raw_err) if raw_err else {}
        except Exception:
            pass
        err_msg = (
            err_data.get('error', {}).get('message')
            or raw_err
            or f'HTTP {exc.code}: {exc.reason}'
        )
        logger.error(f'[WhatsApp API HTTPError] status={exc.code} phone_id={phone_id}: {err_msg}')
        return {'ok': False, 'status_code': exc.code, 'data': err_data, 'error': err_msg}
    except Exception as exc:
        logger.error(f'[WhatsApp API Error] phone_id={phone_id}: {exc}')
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': str(exc)}


def send_text_message(config: WhatsAppConfig, to_phone: str, body_text: str) -> dict:
    """Sends a standard text message via Meta WhatsApp Cloud API."""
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


def send_whatsapp_test_message(
    config: WhatsAppConfig,
    to_phone: str = '',
    custom_text: str = '',
) -> dict:
    """
    Sends a verification test message from /dashboard/whatsapp/test/
    to confirm Meta Cloud API credentials and outbound delivery.
    Accepts 1, 2, or 3 arguments safely.
    """
    target_phone = (
        str(to_phone or '').strip()
        or str(getattr(config, 'test_phone_number', '') or '').strip()
        or str(getattr(getattr(config, 'restaurant', None), 'phone', '') or '').strip()
    )
    if not target_phone:
        return {
            'ok': False,
            'status_code': 0,
            'data': {},
            'error': 'No recipient phone number provided for test message.',
        }
    restaurant_name = config.restaurant.name if config and getattr(config, 'restaurant', None) else 'MenuFlow'
    body_text = (custom_text or '').strip() or (
        f'✅ *{restaurant_name}* — WhatsApp Cloud API connection test successful! '
        'Reply *Menu* anytime to browse our dishes and place an order.'
    )
    return send_text_message(config, target_phone, body_text)


def send_interactive_buttons(config: WhatsAppConfig, to_phone: str, body_text: str, buttons: list) -> dict:
    """Sends up to 3 interactive reply buttons per Meta Cloud API specification."""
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
    Sends an interactive list message (max 10 total rows per Meta spec).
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
            row_obj = {
                'id': str(row['id'])[:200],
                'title': str(row['title'])[:24],
            }
            if row.get('description'):
                row_obj['description'] = str(row['description'])[:72]
            rows_out.append(row_obj)
        formatted_sections.append({
            'title': str(sec.get('title', 'Options'))[:24],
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
                'button': str(button_label)[:20],
                'sections': formatted_sections,
            },
        },
    }
    return _post_graph_api(config, payload)


def _get_active_categories_with_items(restaurant):
    return list(
        MenuCategory.objects.filter(
            restaurant=restaurant,
            is_active=True,
        )
        .annotate(
            avail_count=Count(
                'items',
                filter=Q(items__availability_status=STATUS_AVAILABLE),
            )
        )
        .filter(avail_count__gt=0)
        .order_by('display_order', 'name')
    )


def _format_cart_summary(cart_json: list) -> tuple[str, Decimal]:
    if not cart_json:
        return ('Your cart is empty.', Decimal('0.00'))
    lines = []
    total = Decimal('0.00')
    for entry in cart_json:
        qty = int(entry.get('qty', 1))
        price = Decimal(str(entry.get('price', '0.00')))
        line_total = (price * qty).quantize(Decimal('0.01'))
        total += line_total
        lines.append(f"• {qty}× {entry['name']} — PKR {line_total:,.0f}")
    return ('\n'.join(lines), total.quantize(Decimal('0.01')))


def _build_full_chat_menu(restaurant) -> str:
    items = list(
        MenuItem.objects.filter(
            restaurant=restaurant,
            availability_status=STATUS_AVAILABLE,
        )
        .select_related('category')
        .order_by('category__display_order', 'display_order', 'name')
    )
    if not items:
        return f'*{restaurant.name}* — there are currently no available menu items online.'

    lines = [f'🍽️ *{restaurant.name} — Menu*\n']
    current_cat = None
    for item in items:
        cat_name = item.category.name if item.category else 'Specials'
        if cat_name != current_cat:
            current_cat = cat_name
            lines.append(f'*{cat_name}:*')
        lines.append(f'• {item.name} — *PKR {item.effective_price:,.0f}*')

    lines.append(
        '\n✍️ *Order karne ke liye bas dish ka naam aur quantity likh dein*\n'
        '(Masalan: _2 Nashville Hot Crunch_) ya neeche *Browse Menu* button dabayein:'
    )
    return '\n'.join(lines)


def _send_categories_menu(config: WhatsAppConfig, session: WhatsAppSession, base_url: str = '', greeting: bool = True):
    restaurant = config.restaurant
    categories = _get_active_categories_with_items(restaurant)
    if not categories:
        send_text_message(
            config,
            session.customer_phone,
            f'*{restaurant.name}* — there are currently no available menu items online.',
        )
        return

    full_menu_text = _build_full_chat_menu(restaurant)
    if greeting:
        welcome = (getattr(config, 'welcome_message', '') or '').strip()
        header = f'*{restaurant.name}* — {welcome}\n\n' if welcome else ''
        body_text = f'{header}{full_menu_text}'
    else:
        body_text = full_menu_text

    rows = [
        {
            'id': f'cat_{cat.id}',
            'title': cat.name[:24],
            'description': f'{cat.avail_count} dish{"es" if cat.avail_count != 1 else ""} available',
        }
        for cat in categories
    ]
    sections = [{'title': 'Menu Categories', 'rows': rows}]

    session.state = STATE_SELECTING_CATEGORY
    session.selected_category_id = None
    session.save(update_fields=['state', 'selected_category_id', 'updated_at'])

    send_interactive_list(config, session.customer_phone, body_text[:1024], 'Browse Menu', sections)


def _send_category_items(config: WhatsAppConfig, session: WhatsAppSession, category: MenuCategory):
    items = list(
        MenuItem.objects.filter(
            restaurant=config.restaurant,
            category=category,
            availability_status=STATUS_AVAILABLE,
        ).order_by('display_order', 'name')
    )
    if not items:
        send_text_message(
            config,
            session.customer_phone,
            f'*{config.restaurant.name}* — no dishes are currently available in '
            f'*{category.name}*. Send *Menu* to choose another category.',
        )
        return

    rows = []
    for item in items:
        desc_parts = [f'PKR {item.effective_price:,.0f}']
        if item.description:
            desc_parts.append(item.description.strip()[:45])
        rows.append({
            'id': f'item_{item.id}',
            'title': item.name[:24],
            'description': ' — '.join(desc_parts)[:72],
        })

    sections = [{'title': category.name[:24], 'rows': rows}]
    body_text = (
        f'*{config.restaurant.name}* — *{category.name}* dishes:\n'
        'Tap any dish below to add 1 to your cart.'
    )

    session.state = STATE_SELECTING_ITEM
    session.selected_category_id = category.id
    session.save(update_fields=['state', 'selected_category_id', 'updated_at'])

    send_interactive_list(config, session.customer_phone, body_text, 'Select Dish', sections)


def _add_item_to_cart_and_reply(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    item: MenuItem,
    qty: int = 1,
    send_reply: bool = True,
):
    qty = max(1, min(99, int(qty or 1)))
    cart = list(session.cart_json or [])
    found = False
    for entry in cart:
        if entry.get('menu_item_id') == item.id:
            if int(entry.get('qty', 1)) + qty > 99:
                if send_reply:
                    send_text_message(
                        config,
                        session.customer_phone,
                        f'*{config.restaurant.name}* — the maximum quantity for one dish is 99.',
                    )
                return
            entry['qty'] = int(entry.get('qty', 1)) + qty
            entry['price'] = str(item.effective_price)
            entry['name'] = item.name
            found = True
            break
    if not found:
        cart.append({
            'menu_item_id': item.id,
            'name': item.name,
            'price': str(item.effective_price),
            'qty': qty,
        })

    session.cart_json = cart
    session.state = STATE_CART_REVIEW
    session.save(update_fields=['cart_json', 'state', 'updated_at'])

    if send_reply:
        summary_lines, total = _format_cart_summary(cart)
        body_text = (
            f'*{config.restaurant.name}* — added *{qty}× {item.name}* to your cart!\n\n'
            f'🛒 *Your Cart:*\n{summary_lines}\n\n'
            f'💰 *Total:* PKR {total:,.2f}\n\n'
            'Aur kuch add karna hai toh dish ka naam likhein, warna *Checkout / Order* dabayein ya *"bas confirm"* likhein.'
        )
        buttons = [
            ('act_more', 'Add More Items'),
            ('act_checkout', 'Checkout / Order'),
            ('act_clear', 'Clear Cart'),
        ]
        send_interactive_buttons(config, session.customer_phone, body_text, buttons)


def _ask_order_type(config: WhatsAppConfig, session: WhatsAppSession):
    session.state = STATE_SELECTING_ORDER_TYPE
    session.save(update_fields=['state', 'updated_at'])
    send_interactive_buttons(
        config,
        session.customer_phone,
        'How would you like to receive your order? (Type *Delivery*, *Takeaway*, or *Dine-in* or tap below)',
        [
            ('type_delivery', 'Delivery'),
            ('type_takeaway', 'Takeaway'),
            ('type_dine_in', 'Dine-in'),
        ],
    )


def _finalize_whatsapp_order(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    msg_id: str,
    address: str = '',
    contact_phone: str = '',
) -> Order | None:
    cart = list(session.cart_json or [])
    if not cart:
        _send_categories_menu(config, session, greeting=True)
        return None

    items_payload = [
        {
            'menu_item_id': entry.get('menu_item_id'),
            'name': entry.get('name', 'Menu Item'),
            'price': entry.get('price', '0.00'),
            'quantity': int(entry.get('qty', 1)),
        }
        for entry in cart
    ]

    final_address = (address or '').strip()
    if contact_phone:
        final_address = f'{final_address} (Contact: {contact_phone.strip()})'.strip()

    customer_name = (session.customer_name or '').strip() or f'WhatsApp ({session.customer_phone})'
    try:
        order = create_order(
            restaurant=config.restaurant,
            customer_name=customer_name,
            customer_phone=session.customer_phone,
            items_payload=items_payload,
            order_type=session.order_type or TYPE_DELIVERY,
            customer_address=final_address,
            source=SOURCE_WHATSAPP_BOT,
            external_message_id=msg_id or None,
        )
    except ValueError:
        session.cart_json = []
        session.state = STATE_IDLE
        session.selected_category_id = None
        session.save(update_fields=['cart_json', 'state', 'selected_category_id', 'updated_at'])
        send_text_message(
            config,
            session.customer_phone,
            f'*{config.restaurant.name}* — a cart item is no longer available. '
            'Your cart was cleared; send *Menu* to see current dishes.',
        )
        return None

    session.cart_json = []
    session.state = STATE_IDLE
    session.selected_category_id = None
    session.save(update_fields=['cart_json', 'state', 'selected_category_id', 'updated_at'])

    item_lines = '\n'.join(
        f'• {it.quantity}× {it.item_name} — PKR {it.line_total:,.2f}'
        for it in order.items.all()
    )
    addr_line = f'\n📍 *Address / Table:* {order.customer_address}' if order.customer_address else ''
    receipt = (
        f'*{config.restaurant.name}* — ✅ *Order Received!*\n\n'
        f'🧾 *Order #:* {order.order_code}\n'
        f'🏪 *Restaurant:* {config.restaurant.name}\n'
        f'📦 *Type:* {order.get_order_type_display()}{addr_line}\n\n'
        f'*Items:*\n{item_lines}\n\n'
        f'💰 *Total:* PKR {order.total_amount:,.2f}\n\n'
        f'⏳ *Status:* Pending — We will notify you once confirmed.'
    )
    send_text_message(config, session.customer_phone, receipt)
    return order


def _fallback_match_items(restaurant, text: str, available_items: list[MenuItem]) -> list[tuple[MenuItem, int]]:
    """Fallback matcher when Gemini is unavailable or misses item IDs."""
    clean_words = set(re.findall(r'[a-z0-9]+', text.lower()))
    stopwords = {'do', 'de', 'dena', 'dedo', 'chaie', 'chahiye', 'aur', 'ek', 'ik', 'one', 'please', 'order', 'karo', 'kro'}
    qty_match = re.search(r'\b(\d+)\b', text)
    qty = max(1, min(99, int(qty_match.group(1)))) if qty_match else 1

    keywords = [w for w in clean_words if len(w) >= 3 and w not in stopwords]
    if not keywords:
        return []

    matched = []
    for item in available_items:
        item_words = set(re.findall(r'[a-z0-9]+', item.name.lower()))
        if any(kw in item_words or any(kw in iw for iw in item_words if len(kw) >= 4) for kw in keywords):
            matched.append((item, qty))
            if len(matched) >= 3:
                break
    return matched


def _handle_text_with_gemini(
    config: WhatsAppConfig,
    session: WhatsAppSession,
    text: str,
    msg_id: str,
    base_url: str = '',
) -> bool:
    available_items = list(
        MenuItem.objects.filter(
            restaurant=config.restaurant,
            availability_status=STATUS_AVAILABLE,
        )
        .select_related('category')
        .order_by('category__display_order', 'name')
    )
    menu_catalog = [
        {
            'id': item.id,
            'name': item.name,
            'price': float(item.effective_price),
            'category': item.category.name if item.category else 'General',
        }
        for item in available_items
    ]

    ai_result = parse_message_with_gemini(
        user_text=text,
        restaurant_name=config.restaurant.name,
        menu_items=menu_catalog,
        current_state=session.state or STATE_IDLE,
        has_cart_items=bool(session.cart_json),
    )

    intent = ai_result.get('intent', 'fallback')
    if intent == 'fallback':
        fallback_pairs = _fallback_match_items(config.restaurant, text, available_items)
        if fallback_pairs:
            added_summary = []
            for item, qty in fallback_pairs:
                _add_item_to_cart_and_reply(config, session, item, qty=qty, send_reply=False)
                added_summary.append(f'{qty}× {item.name}')
            summary_lines, total = _format_cart_summary(session.cart_json)
            body_text = (
                f'*{config.restaurant.name}* — added *{", ".join(added_summary)}* to your cart!\n\n'
                f'🛒 *Your Cart:*\n{summary_lines}\n\n'
                f'💰 *Total:* PKR {total:,.2f}\n\n'
                'Aur kuch add karna hai toh dish ka naam likhein, warna *Checkout / Order* dabayein ya *"bas confirm"* likhein.'
            )
            send_interactive_buttons(
                config,
                session.customer_phone,
                body_text,
                [
                    ('act_more', 'Add More Items'),
                    ('act_checkout', 'Checkout / Order'),
                    ('act_clear', 'Clear Cart'),
                ],
            )
            return True
        return False

    ai_reply = (ai_result.get('reply') or '').strip()

    if intent == 'cancel':
        session.cart_json = []
        session.state = STATE_IDLE
        session.selected_category_id = None
        session.save(update_fields=['cart_json', 'state', 'selected_category_id', 'updated_at'])
        send_text_message(
            config,
            session.customer_phone,
            ai_reply
            or f'*{config.restaurant.name}* — 🗑️ Your order/cart has been cancelled. Send *Menu* anytime to start again.',
        )
        return True

    if intent in ('off_topic', 'out_of_menu'):
        send_text_message(
            config,
            session.customer_phone,
            ai_reply
            or f'*{config.restaurant.name}* — Sorry, I can only assist with items on our menu. Send *Menu* to see available dishes.',
        )
        return True

    if intent == 'show_menu':
        session.state = STATE_SELECTING_CATEGORY
        session.save(update_fields=['state', 'updated_at'])
        menu_reply = ai_reply or _build_full_chat_menu(config.restaurant)
        send_text_message(config, session.customer_phone, menu_reply)
        return True

    if intent == 'greet':
        _send_categories_menu(config, session, base_url=base_url, greeting=True)
        return True

    if intent == 'add_items':
        matched_items = ai_result.get('items') or []
        added_summary = []

        for entry in matched_items:
            try:
                item_id = int(entry.get('id'))
                qty = max(1, min(99, int(entry.get('qty') or 1)))
            except (TypeError, ValueError):
                continue

            item = MenuItem.objects.filter(
                pk=item_id,
                restaurant=config.restaurant,
                availability_status=STATUS_AVAILABLE,
            ).first()
            if not item:
                continue

            _add_item_to_cart_and_reply(config, session, item, qty=qty, send_reply=False)
            added_summary.append(f'{qty}× {item.name}')

        if not added_summary:
            fallback_pairs = _fallback_match_items(config.restaurant, text, available_items)
            for item, qty in fallback_pairs:
                _add_item_to_cart_and_reply(config, session, item, qty=qty, send_reply=False)
                added_summary.append(f'{qty}× {item.name}')

        if not added_summary:
            send_text_message(
                config,
                session.customer_phone,
                ai_reply
                or f'*{config.restaurant.name}* — I could not find that dish on our menu. Send *Menu* to browse available dishes.',
            )
            return True

        summary_lines, total = _format_cart_summary(session.cart_json)
        body_text = (
            f'*{config.restaurant.name}* — added *{", ".join(added_summary)}* to your cart!\n\n'
            f'🛒 *Your Cart:*\n{summary_lines}\n\n'
            f'💰 *Total:* PKR {total:,.2f}\n\n'
            'Aur kuch add karna hai toh dish ka naam likhein, warna *Checkout / Order* dabayein ya *"bas confirm"* likhein.'
        )
        buttons = [
            ('act_more', 'Add More Items'),
            ('act_checkout', 'Checkout / Order'),
            ('act_clear', 'Clear Cart'),
        ]
        send_interactive_buttons(config, session.customer_phone, body_text, buttons)
        return True

    if intent == 'confirm_order':
        if not session.cart_json:
            _send_categories_menu(config, session, base_url=base_url, greeting=True)
            return True
        _ask_order_type(config, session)
        return True

    if intent == 'set_delivery_type':
        if not session.cart_json:
            _send_categories_menu(config, session, base_url=base_url, greeting=True)
            return True

        d_type = (ai_result.get('delivery_type') or 'delivery').lower()
        extracted_addr = (ai_result.get('address') or '').strip()
        extracted_phone = (ai_result.get('phone') or '').strip()

        if d_type in ('pickup', 'takeaway'):
            session.order_type = TYPE_TAKEAWAY
            session.save(update_fields=['order_type', 'updated_at'])
            _finalize_whatsapp_order(config, session, msg_id, address='', contact_phone=extracted_phone)
            return True
        elif d_type in ('dine_in', 'dine-in'):
            session.order_type = TYPE_DINE_IN
            session.save(update_fields=['order_type', 'updated_at'])
            if extracted_addr:
                _finalize_whatsapp_order(config, session, msg_id, address=extracted_addr)
                return True
            session.state = STATE_AWAITING_ADDRESS
            session.save(update_fields=['state', 'updated_at'])
            send_text_message(
                config,
                session.customer_phone,
                '🍽️ Great! Please type your *Table Number*:',
            )
            return True
        else:
            session.order_type = TYPE_DELIVERY
            session.save(update_fields=['order_type', 'updated_at'])
            if len(extracted_addr) >= 8:
                _finalize_whatsapp_order(
                    config,
                    session,
                    msg_id,
                    address=extracted_addr,
                    contact_phone=extracted_phone,
                )
                return True
            session.state = STATE_AWAITING_ADDRESS
            session.save(update_fields=['state', 'updated_at'])
            send_text_message(
                config,
                session.customer_phone,
                '🛵 Great! Please type your full *Delivery Address* (house/street/landmark) and *Phone Number*:',
            )
            return True

    if intent == 'set_address':
        if not session.cart_json:
            _send_categories_menu(config, session, base_url=base_url, greeting=True)
            return True

        clean_addr = (ai_result.get('address') or text).strip()
        clean_phone = (ai_result.get('phone') or '').strip()

        if session.order_type == TYPE_DELIVERY and len(clean_addr) < 8:
            send_text_message(
                config,
                session.customer_phone,
                '📍 Please enter a complete delivery address (house/street/area/landmark) and contact number, or send *Cancel* to reset.',
            )
            return True

        _finalize_whatsapp_order(
            config,
            session,
            msg_id,
            address=clean_addr,
            contact_phone=clean_phone,
        )
        return True

    if ai_reply:
        send_text_message(config, session.customer_phone, ai_reply)
        return True

    return False


def handle_incoming_message(
    config: WhatsAppConfig,
    sender_phone: str,
    sender_name: str = '',
    msg_id: str = '',
    msg_type: str = 'text',
    msg_payload: str = '',
    base_url: str = '',
):
    clean_phone = normalize_phone(sender_phone)
    if not clean_phone:
        return

    text = (msg_payload or '').strip() if msg_type == 'text' else ''
    selected_config = _config_for_restaurant_greeting(
        text,
        phone_number_id=config.phone_number_id,
    )
    if selected_config:
        config = selected_config

    session, _ = WhatsAppSession.objects.get_or_create(
        restaurant=config.restaurant,
        customer_phone=clean_phone,
    )

    if msg_id and session.last_message_id == msg_id:
        logger.info(f'[WhatsApp Bot] Ignoring duplicate msg_id={msg_id} for {clean_phone}')
        return

    session.last_message_id = msg_id or ''
    if sender_name:
        session.customer_name = sender_name.strip()[:120]
    session.save(update_fields=['last_message_id', 'customer_name', 'updated_at'])

    reply_id = (msg_payload or '').strip() if msg_type in ('interactive', 'button') else ''
    lower_text = text.lower()

    if lower_text in RESET_TRIGGERS or selected_config:
        _send_categories_menu(config, session, base_url=base_url, greeting=True)
        return

    if reply_id == 'act_more':
        _send_categories_menu(config, session, base_url=base_url, greeting=False)
        return

    if reply_id == 'act_clear':
        session.cart_json = []
        session.state = STATE_IDLE
        session.selected_category_id = None
        session.save(update_fields=['cart_json', 'state', 'selected_category_id', 'updated_at'])
        send_text_message(
            config,
            session.customer_phone,
            f'*{config.restaurant.name}* — 🗑️ Your cart has been cleared. '
            'Send *Menu* anytime to start a new order.',
        )
        return

    if reply_id == 'act_checkout' or lower_text == 'checkout':
        if not session.cart_json:
            _send_categories_menu(config, session, base_url=base_url, greeting=True)
            return
        _ask_order_type(config, session)
        return

    if reply_id.startswith('cat_'):
        try:
            cat_id = int(reply_id.split('_', 1)[1])
            cat = MenuCategory.objects.get(pk=cat_id, restaurant=config.restaurant, is_active=True)
            _send_category_items(config, session, cat)
            return
        except (ValueError, MenuCategory.DoesNotExist):
            _send_categories_menu(config, session, base_url=base_url, greeting=False)
            return

    if session.state == STATE_SELECTING_CATEGORY and text.isdigit():
        categories = _get_active_categories_with_items(config.restaurant)
        idx = int(text) - 1
        if 0 <= idx < len(categories):
            _send_category_items(config, session, categories[idx])
            return

    if reply_id.startswith('item_'):
        try:
            item_id = int(reply_id.split('_', 1)[1])
            item = MenuItem.objects.get(
                pk=item_id,
                restaurant=config.restaurant,
                availability_status=STATUS_AVAILABLE,
            )
            _add_item_to_cart_and_reply(config, session, item)
            return
        except (ValueError, MenuItem.DoesNotExist):
            send_text_message(
                config,
                session.customer_phone,
                'Sorry, that dish is no longer available. Send *Menu* to view current dishes.',
            )
            return

    if session.state == STATE_SELECTING_ITEM and text.isdigit() and session.selected_category_id:
        items = list(
            MenuItem.objects.filter(
                restaurant=config.restaurant,
                category_id=session.selected_category_id,
                availability_status=STATUS_AVAILABLE,
            ).order_by('display_order', 'name')
        )
        idx = int(text) - 1
        if 0 <= idx < len(items):
            _add_item_to_cart_and_reply(config, session, items[idx])
            return

    if reply_id in ('type_delivery', 'type_takeaway', 'type_dine_in') or (
        session.state == STATE_SELECTING_ORDER_TYPE
        and lower_text in ('delivery', 'takeaway', 'dine-in', 'dine in', 'dine_in')
    ):
        if reply_id == 'type_takeaway' or lower_text == 'takeaway':
            session.order_type = TYPE_TAKEAWAY
            session.save(update_fields=['order_type', 'updated_at'])
            _finalize_whatsapp_order(config, session, msg_id, address='')
            return
        elif reply_id == 'type_dine_in' or lower_text in ('dine-in', 'dine in', 'dine_in'):
            session.order_type = TYPE_DINE_IN
            session.state = STATE_AWAITING_ADDRESS
            session.save(update_fields=['order_type', 'state', 'updated_at'])
            send_text_message(
                config,
                session.customer_phone,
                '🍽️ Great! Please type your *Table Number*:',
            )
            return
        else:
            session.order_type = TYPE_DELIVERY
            session.state = STATE_AWAITING_ADDRESS
            session.save(update_fields=['order_type', 'state', 'updated_at'])
            send_text_message(
                config,
                session.customer_phone,
                '🛵 Great! Please type your full *Delivery Address* (house/street/landmark) and *Phone Number*:',
            )
            return

    if msg_type == 'text' and text and not text.isdigit():
        if _handle_text_with_gemini(config, session, text, msg_id, base_url=base_url):
            return

    if session.state == STATE_AWAITING_ADDRESS and text:
        if session.order_type == TYPE_DELIVERY and len(text) < 8:
            send_text_message(
                config,
                session.customer_phone,
                '📍 Please enter a complete delivery address (house/street/landmark) and phone number, or send *Menu* to restart.',
            )
            return
        _finalize_whatsapp_order(config, session, msg_id, address=text)
        return

    _send_categories_menu(config, session, base_url=base_url, greeting=True)


def send_order_status_notification(config: WhatsAppConfig, order: Order) -> dict:
    status_messages = {
        getattr(Order, 'STATUS_CONFIRMED', 'confirmed'): (
            f'✅ Good news {order.customer_name}! Your order *#{order.order_code}* at '
            f'*{order.restaurant.name}* (PKR {order.total_amount:,.2f}) has been *Confirmed*!'
        ),
        getattr(Order, 'STATUS_PREPARING', 'preparing'): (
            f'👨‍🍳 Your order *#{order.order_code}* at *{order.restaurant.name}* '
            f'is now *being prepared* in the kitchen!'
        ),
        getattr(Order, 'STATUS_COMPLETED', 'completed'): (
            f'🎉 Your order *#{order.order_code}* from *{order.restaurant.name}* is *Completed*! '
            f'Thank you for dining with us.'
        ),
        getattr(Order, 'STATUS_CANCELLED', 'cancelled'): (
            f'❌ Sorry {order.customer_name}, your order *#{order.order_code}* at '
            f'*{order.restaurant.name}* was *Cancelled*. Reply here if you need assistance.'
        ),
    }
    text = status_messages.get(order.status)
    if not text:
        return {'ok': False, 'status_code': 0, 'data': {}, 'error': 'No notification template for status'}
    return send_text_message(config, order.customer_phone, text)