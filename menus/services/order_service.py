"""
Order Service Layer
Single source of truth for order creation, phone normalization, status transitions,
and WhatsApp notification dispatch.
"""

from decimal import Decimal
import logging
import re
import urllib.parse

from django.db import transaction
from django.utils import timezone

from menus.models import MenuItem, Order, OrderItem

logger = logging.getLogger(__name__)


def normalize_phone(raw_phone: str) -> str:
    """
    Normalizes raw customer phone string by stripping whitespace, hyphens, and symbols.
    Converts standard Pakistani local mobile formats (03001234567, 3001234567, +923001234567)
    into international E.164 digits format (923001234567).
    """
    if not raw_phone:
        return ''
    raw_value = str(raw_phone).strip()
    if raw_value.startswith('user:'):
        recipient_id = raw_value[5:]
        if re.fullmatch(r'[A-Za-z0-9._:-]{1,140}', recipient_id):
            return f'user:{recipient_id}'
        return ''
    digits = re.sub(r'\D', '', raw_value)
    if not digits:
        return ''

    # Handle double leading zeros: 0092300... -> 92300...
    if digits.startswith('0092'):
        digits = digits[2:]

    # Handle local 03xx: 03001234567 (11 digits) -> 923001234567
    if digits.startswith('03') and len(digits) == 11:
        digits = '92' + digits[1:]

    # Handle short 3xx: 3001234567 (10 digits) -> 923001234567
    elif digits.startswith('3') and len(digits) == 10:
        digits = '92' + digits

    return digits


def normalize_whatsapp_recipient(raw_recipient: str, is_user_id: bool = False) -> str:
    """Normalize phone numbers while preserving opaque Meta user identifiers."""
    raw_value = str(raw_recipient or '').strip()
    if is_user_id:
        if re.fullmatch(r'[A-Za-z0-9._:-]{1,140}', raw_value):
            return f'user:{raw_value}'
        return ''
    return normalize_phone(raw_value)


def build_whatsapp_menu_url(restaurant) -> str:
    """Builds a WhatsApp deep link that opens this restaurant's menu conversation."""
    phone = normalize_phone(restaurant.contact_number)
    if not phone:
        return ''
    text = urllib.parse.quote(f'Hi {restaurant.slug}')
    return f'https://wa.me/{phone}?text={text}'


def generate_next_order_code(restaurant) -> str:
    """
    Generates a human-friendly sequential order code unique to the restaurant,
    e.g. ORD-1001, ORD-1002.
    """
    last_order = (
        Order.objects.filter(restaurant=restaurant)
        .order_by('-id')
        .first()
    )
    start_num = 1001
    if last_order and last_order.order_code and last_order.order_code.startswith('ORD-'):
        try:
            val = int(last_order.order_code.split('-')[1])
            start_num = val + 1
        except (IndexError, ValueError):
            start_num = Order.objects.filter(restaurant=restaurant).count() + 1001

    candidate = f'ORD-{start_num}'
    # Double-check against collision
    while Order.objects.filter(restaurant=restaurant, order_code=candidate).exists():
        start_num += 1
        candidate = f'ORD-{start_num}'
    return candidate


def create_order(
    restaurant,
    customer_name: str,
    customer_phone: str,
    items_payload: list,
    order_type: str = Order.TYPE_DELIVERY,
    customer_address: str = '',
    notes: str = '',
    source: str = Order.SOURCE_WHATSAPP_BOT,
    external_message_id: str = None,
) -> Order:
    """
    Idempotent order creation service.
    Validates restaurant scoping, computes line totals and total amount server-side,
    and applies the Snapshot Pattern to lock item names and unit prices forever.
    """
    clean_phone = normalize_phone(customer_phone)
    if not clean_phone:
        raise ValueError('A valid customer phone number or WhatsApp user ID is required.')
    if not isinstance(items_payload, (list, tuple)) or not items_payload:
        raise ValueError('An order must contain at least one item.')

    # 1. Idempotency Check: if external_message_id already exists for this restaurant, return existing
    if external_message_id:
        existing = Order.objects.filter(
            restaurant=restaurant,
            external_message_id=external_message_id,
        ).first()
        if existing:
            logger.info(
                f"[Idempotent Duplicate] Order {existing.order_code} already exists for external_message_id={external_message_id}"
            )
            return existing

    if order_type not in dict(Order.ORDER_TYPE_CHOICES):
        order_type = Order.TYPE_DELIVERY

    if source not in dict(Order.SOURCE_CHOICES):
        source = Order.SOURCE_WHATSAPP_BOT

    with transaction.atomic():
        order_code = generate_next_order_code(restaurant)

        order = Order.objects.create(
            restaurant=restaurant,
            order_code=order_code,
            customer_name=(customer_name or 'Valued Customer').strip(),
            customer_phone=clean_phone,
            order_type=order_type,
            customer_address=(customer_address or '').strip(),
            notes=(notes or '').strip(),
            source=source,
            external_message_id=external_message_id or None,
            status=Order.STATUS_PENDING,
            total_amount=Decimal('0.00'),
        )

        total_amount = Decimal('0.00')

        # 2. Process items payload and freeze snapshots
        for entry in items_payload:
            if not isinstance(entry, dict):
                raise ValueError('Each order item must be an object.')

            menu_item = None
            item_name = ''
            unit_price = Decimal('0.00')
            raw_qty = entry.get('quantity', 1)
            if isinstance(raw_qty, bool) or not str(raw_qty).isdigit():
                raise ValueError('Order item quantities must be positive whole numbers.')
            qty = int(raw_qty)
            if not 1 <= qty <= 99:
                raise ValueError('Order item quantities must be between 1 and 99.')

            # If menu_item object or id provided
            item_id = entry.get('menu_item_id')
            if item_id is None and isinstance(entry.get('menu_item'), MenuItem):
                item_id = entry['menu_item'].pk

            if item_id is not None:
                if isinstance(item_id, bool):
                    raise ValueError('The selected menu item is invalid or unavailable.')
                # Strictly enforce multi-tenant isolation: menu item must belong to restaurant
                try:
                    menu_item = MenuItem.objects.get(
                        pk=int(item_id),
                        restaurant=restaurant,
                        availability_status=MenuItem.STATUS_AVAILABLE,
                    )
                    item_name = menu_item.name
                    unit_price = Decimal(str(menu_item.effective_price))
                except (MenuItem.DoesNotExist, TypeError, ValueError):
                    raise ValueError('The selected menu item is invalid or unavailable.')

            # Fallback to direct name & price if specified
            if not item_name and entry.get('name'):
                item_name = str(entry['name']).strip()
            if menu_item is None and (
                entry.get('unit_price') is not None or entry.get('price') is not None
            ):
                raw_price = entry.get('unit_price') if entry.get('unit_price') is not None else entry.get('price')
                try:
                    unit_price = Decimal(str(raw_price))
                except Exception as exc:
                    raise ValueError('Order item prices must be valid decimal amounts.') from exc

            if not item_name:
                raise ValueError('Order items must include a valid menu item or item name.')
            if not unit_price.is_finite() or unit_price < 0:
                raise ValueError('Order item prices must be non-negative decimal amounts.')

            line_total = (unit_price * qty).quantize(Decimal('0.01'))
            total_amount += line_total

            OrderItem.objects.create(
                order=order,
                menu_item=menu_item,
                item_name=item_name,
                unit_price=unit_price,
                quantity=qty,
                line_total=line_total,
            )

        order.total_amount = total_amount.quantize(Decimal('0.01'))
        order.save(update_fields=['total_amount'])

    logger.info(f"Order created: {order.order_code} for {restaurant.name} (PKR {order.total_amount})")
    return order


def update_order_status(order: Order, new_status: str) -> Order:
    """
    Validates and updates order status with automatic timestamp tracking.
    Triggers WhatsApp status notification on transition.
    """
    valid_statuses = dict(Order.STATUS_CHOICES)
    if new_status not in valid_statuses:
        raise ValueError(f"Invalid order status '{new_status}'. Allowed: {list(valid_statuses.keys())}")

    if order.status == new_status:
        return order

    old_status = order.status
    now = timezone.now()
    update_fields = ['status']

    order.status = new_status

    if new_status in (Order.STATUS_CONFIRMED, Order.STATUS_PREPARING) and not order.confirmed_at:
        order.confirmed_at = now
        update_fields.append('confirmed_at')

    if new_status == Order.STATUS_COMPLETED and not order.completed_at:
        order.completed_at = now
        update_fields.append('completed_at')

    order.save(update_fields=update_fields)

    on_order_status_changed(order, old_status, new_status)
    return order


def on_order_status_changed(order: Order, old_status: str, new_status: str):
    """
    Sends a Meta WhatsApp Cloud API notification when an order's status
    changes. Wrapped safely in try/except so dashboard status updates never fail.
    """
    logger.info(
        f"[Hook on_order_status_changed] Order #{order.order_code} ({order.restaurant.name}) "
        f"transitioned from {old_status} -> {new_status} (Customer: {order.customer_phone})"
    )
    if order.source not in (Order.SOURCE_WHATSAPP_BOT, Order.SOURCE_WHATSAPP_DIRECT):
        return
    try:
        config = getattr(order.restaurant, 'whatsapp_config', None)
        if config and config.is_enabled and order.customer_phone:
            from menus.services.whatsapp_service import send_order_status_notification
            res = send_order_status_notification(config, order)
            if not res.get('ok'):
                logger.warning(
                    f"[Hook on_order_status_changed] Notification not delivered for "
                    f"Order #{order.order_code} ({new_status}): {res.get('error')}"
                )
    except Exception as exc:
        logger.warning(
            f"[Hook on_order_status_changed] WhatsApp notification skipped/failed safely for "
            f"Order #{order.order_code}: {exc}"
        )


def build_whatsapp_reply_url(order: Order) -> str:
    """
    Generates a pre-filled https://wa.me/<customer_phone>?text=... link
    allowing restaurant staff to send instant WhatsApp confirmations with one click.
    """
    phone = order.customer_phone or ''
    if phone.startswith('user:'):
        return ''
    status_msg = {
        Order.STATUS_PENDING: "has been received and is pending confirmation",
        Order.STATUS_CONFIRMED: "has been confirmed! We are preparing your delicious meal now",
        Order.STATUS_PREPARING: "is in the kitchen being prepared with fresh ingredients",
        Order.STATUS_COMPLETED: "is complete! Thank you for ordering with us",
        Order.STATUS_CANCELLED: "could not be fulfilled and has been cancelled",
    }.get(order.status, f"status is {order.get_status_display()}")

    items_text = ", ".join(f"{it.quantity}× {it.item_name}" for it in order.items.all()[:4])
    if order.items.count() > 4:
        items_text += f" (+{order.items.count() - 4} more)"

    type_text = order.get_order_type_display()
    dest = f" for {type_text}"
    if order.customer_address:
        dest += f" to {order.customer_address[:40]}"

    text = (
        f"Hi {order.customer_name}! 👋\n\n"
        f"Your order *#{order.order_code}* at *{order.restaurant.name}* {status_msg}.\n\n"
        f"📦 *Items:* {items_text}\n"
        f"💰 *Total:* PKR {order.total_amount:,.2f}{dest}\n\n"
        f"Need assistance? Reply directly to this message. Enjoy your meal!"
    )

    encoded = urllib.parse.quote(text)
    return f"https://wa.me/{phone}?text={encoded}"