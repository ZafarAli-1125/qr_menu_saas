import io
import hashlib
import hmac
import json
import logging
import os
import random
import time
import uuid
from datetime import datetime, time as dt_time, timedelta
from decimal import Decimal

from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.cache import cache
from django.db import IntegrityError, models, transaction
from django.db.models import Count, Prefetch, Q, Sum
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST

from .forms import (
    DashboardThemeForm,
    LoginForm,
    MenuCategoryForm,
    MenuItemForm,
    PublicMenuThemeForm,
    RestaurantForm,
    SignupForm,
    WhatsAppConfigForm,
)
from .models import (
    DashboardThemeSelection,
    MenuCategory,
    MenuItem,
    Order,
    OrderItem,
    ProcessedWebhookMessage,
    PublicMenuThemeSelection,
    Restaurant,
    WhatsAppConfig,
    WhatsAppSession,
)
from .prism_themes import build_theme_cards_metadata, resolve_prism_preset
from .services.order_service import (
    build_whatsapp_menu_url,
    build_whatsapp_reply_url,
    create_order,
    normalize_phone,
    normalize_whatsapp_recipient,
    update_order_status,
)
from .services.whatsapp_service import (
    handle_incoming_message,
    send_text_message,
)

logger = logging.getLogger(__name__)


def _rate_limit_exceeded(request, scope, limit, window_seconds=60):
    client_ip = request.META.get('REMOTE_ADDR', 'unknown')
    client_key = hashlib.sha256(client_ip.encode('utf-8')).hexdigest()
    bucket = int(time.time() // window_seconds)
    key = f'menuflow:rate:{scope}:{bucket}:{client_key}'
    if cache.add(key, 1, timeout=window_seconds * 2):
        return False
    try:
        count = cache.incr(key)
    except ValueError:
        cache.add(key, 1, timeout=window_seconds * 2)
        return False
    return count > limit


def _get_active_restaurant(request):
    """Resolve the currently selected restaurant from session or database."""
    if not request.user.is_authenticated:
        return None
    owned_restaurants = Restaurant.objects.filter(owner=request.user)
    active_id = request.session.get('active_restaurant_id')
    if active_id:
        restaurant = owned_restaurants.filter(pk=active_id).first()
        if restaurant:
            return restaurant
    restaurant = owned_restaurants.first()
    if restaurant:
        request.session['active_restaurant_id'] = restaurant.id
    return restaurant


def _get_owned_restaurant(request, pk):
    return get_object_or_404(Restaurant, pk=pk, owner=request.user)


def login_view(request):
    if request.user.is_authenticated:
        return redirect('menus:dashboard_overview')

    next_url = request.GET.get('next') or request.POST.get('next')
    if request.method == 'POST':
        form = LoginForm(request.POST, request=request)
        if form.is_valid():
            login(request, form.get_user())
            if not form.cleaned_data['remember_me']:
                request.session.set_expiry(0)
            if next_url and url_has_allowed_host_and_scheme(
                next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)
            return redirect('menus:dashboard_overview')
    else:
        form = LoginForm(request=request)
    return render(request, 'auth/login.html', {'form': form, 'next': next_url})


def signup_view(request):
    if request.user.is_authenticated:
        return redirect('menus:dashboard_overview')

    if request.method == 'POST':
        form = SignupForm(request.POST)
        if form.is_valid():
            full_name = form.cleaned_data['full_name']
            name_parts = full_name.split(' ', 1)
            legacy_restaurants = Restaurant.objects.filter(owner__isnull=True)
            try:
                from django.contrib.auth import get_user_model

                user = get_user_model().objects.create_user(
                    username=form.cleaned_data['username'],
                    email=form.cleaned_data['email'],
                    password=form.cleaned_data['password'],
                    first_name=name_parts[0],
                    last_name=name_parts[1] if len(name_parts) > 1 else '',
                )
            except IntegrityError:
                form.add_error('username', 'This username is already in use.')
            else:
                legacy_restaurants.update(owner=user)
                messages.success(request, 'Your account was created. You can now sign in.')
                return redirect('menus:login')
    else:
        form = SignupForm()
    return render(request, 'auth/signup.html', {'form': form})


@require_POST
def logout_view(request):
    logout(request)
    return redirect('menus:login')


@login_required
def switch_restaurant(request, restaurant_id):
    restaurant = _get_owned_restaurant(request, restaurant_id)
    request.session['active_restaurant_id'] = restaurant.id
    messages.success(request, f'Switched workspace to "{restaurant.name}".')
    next_url = request.META.get('HTTP_REFERER') or 'menus:dashboard_overview'
    if next_url.startswith('http'):
        return redirect('menus:dashboard_overview')
    return redirect(next_url)


# ---------------------------------------------------------------------------
# Dashboard Overview
# ---------------------------------------------------------------------------

@login_required
def dashboard_overview(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return render(request, 'dashboard/overview.html', {'restaurant': None})

    categories = restaurant.categories.all()
    items = restaurant.items.select_related('category').all()
    available_count = items.filter(availability_status=MenuItem.STATUS_AVAILABLE).count()
    out_of_stock_count = items.filter(availability_status=MenuItem.STATUS_OUT_OF_STOCK).count()
    discounted_count = items.filter(discount_price__isnull=False).count()
    recent_items = items.order_by('-updated_at')[:6]
    public_url = request.build_absolute_uri(restaurant.get_public_menu_url())

    theme_config = DashboardThemeSelection.get_active_config()
    resolved_theme = resolve_prism_preset(theme_config.theme, theme_config.color_type)

    context = {
        'restaurant': restaurant,
        'total_categories': categories.count(),
        'total_items': items.count(),
        'available_count': available_count,
        'out_of_stock_count': out_of_stock_count,
        'discounted_count': discounted_count,
        'recent_items': recent_items,
        'public_url': public_url,
        'public_theme_label': dict(PublicMenuThemeSelection.THEME_CHOICES).get(
            restaurant.active_public_theme, 'Classic Printed Card'
        ),
        'dashboard_theme_label': (
            f"{resolved_theme['theme_meta']['name']} ({resolved_theme['color_meta']['label']})"
        ),
    }
    return render(request, 'dashboard/overview.html', context)


# ---------------------------------------------------------------------------
# Restaurant Profile Management
# ---------------------------------------------------------------------------

@login_required
def restaurant_list(request):
    restaurants = Restaurant.objects.filter(owner=request.user).annotate(
        category_count=Count('categories', distinct=True),
        item_count=Count('items', distinct=True),
    )
    return render(request, 'dashboard/restaurant_list.html', {'restaurants': restaurants})


@login_required
def restaurant_create(request):
    if request.method == 'POST':
        form = RestaurantForm(request.POST, request.FILES)
        if form.is_valid():
            restaurant = form.save(commit=False)
            restaurant.owner = request.user
            restaurant.save()
            request.session['active_restaurant_id'] = restaurant.id
            messages.success(request, f'Restaurant "{restaurant.name}" created successfully.')
            return redirect('menus:dashboard_overview')
    else:
        form = RestaurantForm()
    return render(request, 'dashboard/restaurant_form.html', {
        'form': form,
        'is_create': True,
        'page_title': 'Add New Restaurant',
    })


@login_required
def restaurant_profile(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return redirect('menus:restaurant_create')
    return restaurant_edit(request, pk=restaurant.pk)


@login_required
def restaurant_edit(request, pk):
    restaurant = _get_owned_restaurant(request, pk)
    if request.method == 'POST':
        form = RestaurantForm(request.POST, request.FILES, instance=restaurant)
        if form.is_valid():
            restaurant = form.save()
            request.session['active_restaurant_id'] = restaurant.id
            messages.success(request, f'Profile for "{restaurant.name}" updated.')
            return redirect('menus:restaurant_profile')
    else:
        form = RestaurantForm(instance=restaurant)
    return render(request, 'dashboard/restaurant_form.html', {
        'form': form,
        'restaurant': restaurant,
        'is_create': False,
        'page_title': f'Restaurant Profile — {restaurant.name}',
    })


@login_required
@require_POST
def restaurant_delete(request, pk):
    restaurant = _get_owned_restaurant(request, pk)
    name = restaurant.name
    restaurant.delete()
    if request.session.get('active_restaurant_id') == pk:
        next_rest = Restaurant.objects.filter(owner=request.user).first()
        request.session['active_restaurant_id'] = next_rest.id if next_rest else None
    messages.success(request, f'Restaurant "{name}" deleted.')
    return redirect('menus:restaurant_list')


# ---------------------------------------------------------------------------
# Menu Categories Management
# ---------------------------------------------------------------------------

@login_required
def category_list(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        messages.info(request, 'Please create a restaurant first.')
        return redirect('menus:restaurant_create')

    categories = restaurant.categories.annotate(item_count=Count('items'))
    return render(request, 'dashboard/category_list.html', {
        'restaurant': restaurant,
        'categories': categories,
    })


@login_required
def category_create(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return redirect('menus:restaurant_create')

    if request.method == 'POST':
        form = MenuCategoryForm(request.POST, request.FILES, restaurant=restaurant)
        if form.is_valid():
            category = form.save(commit=False)
            category.restaurant = restaurant
            category.save()
            messages.success(request, f'Category "{category.name}" added.')
            return redirect('menus:category_list')
    else:
        next_order = (restaurant.categories.count() + 1) * 10
        form = MenuCategoryForm(restaurant=restaurant, initial={'display_order': next_order})

    return render(request, 'dashboard/category_form.html', {
        'form': form,
        'restaurant': restaurant,
        'is_create': True,
        'page_title': 'Add Menu Category',
    })


@login_required
def category_edit(request, pk):
    restaurant = _get_active_restaurant(request)
    category = get_object_or_404(MenuCategory, pk=pk, restaurant=restaurant)
    if request.method == 'POST':
        form = MenuCategoryForm(
            request.POST, request.FILES, instance=category, restaurant=restaurant
        )
        if form.is_valid():
            form.save()
            messages.success(request, f'Category "{category.name}" updated.')
            return redirect('menus:category_list')
    else:
        form = MenuCategoryForm(instance=category, restaurant=restaurant)

    return render(request, 'dashboard/category_form.html', {
        'form': form,
        'restaurant': restaurant,
        'category': category,
        'is_create': False,
        'page_title': f'Edit Category — {category.name}',
    })


@login_required
@require_POST
def category_delete(request, pk):
    restaurant = _get_active_restaurant(request)
    category = get_object_or_404(MenuCategory, pk=pk, restaurant=restaurant)
    name = category.name
    category.delete()
    messages.success(request, f'Category "{name}" and its items were deleted.')
    return redirect('menus:category_list')


# ---------------------------------------------------------------------------
# Menu Items Management
# ---------------------------------------------------------------------------

@login_required
def item_list(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return redirect('menus:restaurant_create')

    items = restaurant.items.select_related('category').all()
    categories = restaurant.categories.all()

    selected_category = request.GET.get('category', '')
    selected_status = request.GET.get('status', '')
    search_query = request.GET.get('q', '').strip()

    if selected_category:
        items = items.filter(category_id=selected_category)
    if selected_status in (MenuItem.STATUS_AVAILABLE, MenuItem.STATUS_OUT_OF_STOCK):
        items = items.filter(availability_status=selected_status)
    if search_query:
        items = items.filter(
            Q(name__icontains=search_query) | Q(description__icontains=search_query)
        )

    return render(request, 'dashboard/item_list.html', {
        'restaurant': restaurant,
        'items': items,
        'categories': categories,
        'selected_category': selected_category,
        'selected_status': selected_status,
        'search_query': search_query,
    })


@login_required
def item_create(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return redirect('menus:restaurant_create')

    if not restaurant.categories.exists():
        messages.info(request, 'Create at least one menu category before adding menu items.')
        return redirect('menus:category_create')

    if request.method == 'POST':
        form = MenuItemForm(request.POST, request.FILES, restaurant=restaurant)
        if form.is_valid():
            item = form.save(commit=False)
            item.restaurant = restaurant
            item.save()
            messages.success(request, f'Menu item "{item.name}" created.')
            return redirect('menus:item_list')
    else:
        form = MenuItemForm(restaurant=restaurant)

    return render(request, 'dashboard/item_form.html', {
        'form': form,
        'restaurant': restaurant,
        'is_create': True,
        'page_title': 'Add Menu Item',
    })


@login_required
def item_edit(request, pk):
    restaurant = _get_active_restaurant(request)
    item = get_object_or_404(MenuItem, pk=pk, restaurant=restaurant)
    if request.method == 'POST':
        form = MenuItemForm(request.POST, request.FILES, instance=item, restaurant=restaurant)
        if form.is_valid():
            form.save()
            messages.success(request, f'Menu item "{item.name}" updated.')
            return redirect('menus:item_list')
    else:
        form = MenuItemForm(instance=item, restaurant=restaurant)

    return render(request, 'dashboard/item_form.html', {
        'form': form,
        'restaurant': restaurant,
        'item': item,
        'is_create': False,
        'page_title': f'Edit Item — {item.name}',
    })


@login_required
@require_POST
def item_delete(request, pk):
    restaurant = _get_active_restaurant(request)
    item = get_object_or_404(MenuItem, pk=pk, restaurant=restaurant)
    name = item.name
    item.delete()
    messages.success(request, f'Menu item "{name}" deleted.')
    return redirect('menus:item_list')


@login_required
@require_POST
def item_toggle_availability(request, pk):
    restaurant = _get_active_restaurant(request)
    item = get_object_or_404(MenuItem, pk=pk, restaurant=restaurant)
    if item.availability_status == MenuItem.STATUS_AVAILABLE:
        item.availability_status = MenuItem.STATUS_OUT_OF_STOCK
    else:
        item.availability_status = MenuItem.STATUS_AVAILABLE
    item.save(update_fields=['availability_status', 'updated_at'])
    messages.success(
        request,
        f'"{item.name}" marked as {item.get_availability_status_display()}.',
    )
    return redirect('menus:item_list')


# ---------------------------------------------------------------------------
# Public Menu Theme Selection (3 Card Themes)
# ---------------------------------------------------------------------------

PUBLIC_THEME_METADATA = [
    {
        'key': PublicMenuThemeSelection.THEME_CLASSIC_GREEN,
        'name': 'Classic Printed Card',
        'tagline': 'Crisp white & olive-green split sidebar with overlapping round photos',
        'highlights': [
            'Realistic 3D book page-flip',
            'Split green sidebar with vertical MENU',
            '4 categories per page, overlapping round photos',
        ],
    },
    {
        'key': PublicMenuThemeSelection.THEME_STREET_FLYER,
        'name': 'Street Food Flyer',
        'tagline': 'Crimson wave header & clean white list layout — crisp food flyer style',
        'highlights': [
            'Realistic 3D book page-flip',
            'Blurred banner + double wave divider',
            '4 categories per page, left-text / right-image rows',
        ],
    },
    {
        'key': PublicMenuThemeSelection.THEME_DARK_BISTRO,
        'name': 'Dark Bistro Poster',
        'tagline': 'Charcoal chalkboard poster with orange accents',
        'highlights': [
            'Realistic 3D book page-flip',
            'Dark chalkboard & vibrant orange zigzag',
            '4 categories per page with flush edge pills',
        ],
    },
]


@login_required
def public_theme_settings(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return redirect('menus:restaurant_create')

    config, _ = PublicMenuThemeSelection.objects.get_or_create(restaurant=restaurant)
    if request.method == 'POST':
        form = PublicMenuThemeForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            messages.success(
                request,
                f'Public menu theme for "{restaurant.name}" set to {config.get_theme_display()}.',
            )
            return redirect('menus:public_theme_settings')
    else:
        form = PublicMenuThemeForm(instance=config)

    preview_theme = request.GET.get('preview') or config.theme
    valid_keys = [t['key'] for t in PUBLIC_THEME_METADATA]
    if preview_theme not in valid_keys:
        preview_theme = config.theme

    return render(request, 'dashboard/public_themes.html', {
        'restaurant': restaurant,
        'config': config,
        'form': form,
        'themes': PUBLIC_THEME_METADATA,
        'preview_theme': preview_theme,
        'public_url': request.build_absolute_uri(restaurant.get_public_menu_url()),
    })


# ---------------------------------------------------------------------------
# Dashboard Theme Selection (Glassy Prism Variants + Color Types)
# ---------------------------------------------------------------------------

DASHBOARD_THEME_METADATA, _ = build_theme_cards_metadata()


@login_required
def dashboard_theme_settings(request):
    config = DashboardThemeSelection.get_active_config()
    if request.method == 'POST':
        form = DashboardThemeForm(request.POST, instance=config)
        if form.is_valid():
            saved_config = form.save()
            resolved = resolve_prism_preset(saved_config.theme, saved_config.color_type)
            if (
                saved_config.theme != resolved['theme']
                or saved_config.color_type != resolved['color_type']
            ):
                saved_config.theme = resolved['theme']
                saved_config.color_type = resolved['color_type']
                saved_config.save(update_fields=['theme', 'color_type', 'updated_at'])

            request.session['dashboard_theme'] = saved_config.theme
            request.session['dashboard_color_type'] = saved_config.color_type
            request.session.modified = True

            messages.success(
                request,
                (
                    f"Dashboard theme updated to {resolved['theme_meta']['name']} "
                    f"({resolved['color_meta']['label']})."
                ),
            )
            return redirect('menus:dashboard_theme_settings')

        messages.error(
            request,
            'Could not save dashboard theme. Please select a valid Glassy Prism theme and color type.',
        )
    else:
        form = DashboardThemeForm(instance=config)

    resolved_active = resolve_prism_preset(config.theme, config.color_type)
    cards, js_presets = build_theme_cards_metadata(active_color_key=resolved_active['color_type'])

    return render(request, 'dashboard/dashboard_themes.html', {
        'config': config,
        'form': form,
        'themes': cards,
        'active_theme_key': resolved_active['theme'],
        'active_color_key': resolved_active['color_type'],
        'active_theme_meta': resolved_active['theme_meta'],
        'active_color_meta': resolved_active['color_meta'],
        'prism_presets': js_presets,
    })


# ---------------------------------------------------------------------------
# QR Code View & Image Endpoint
# ---------------------------------------------------------------------------

@login_required
def qr_code_view(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return redirect('menus:restaurant_create')

    public_url = request.build_absolute_uri(restaurant.get_public_menu_url())
    return render(request, 'dashboard/qr_code.html', {
        'restaurant': restaurant,
        'public_url': public_url,
        'whatsapp_url': build_whatsapp_menu_url(restaurant),
    })


@login_required
def qr_code_image(request):
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return HttpResponse(status=404)

    qr_type = request.GET.get('type', 'menu')
    if qr_type == 'whatsapp':
        qr_target_url = build_whatsapp_menu_url(restaurant)
        if not qr_target_url:
            return HttpResponseBadRequest('Add a restaurant contact number to generate a WhatsApp QR code.')
        filename = f'{restaurant.slug}-whatsapp-qr.png'
    elif qr_type == 'menu':
        qr_target_url = request.build_absolute_uri(restaurant.get_public_menu_url())
        filename = f'{restaurant.slug}-menu-qr.png'
    else:
        return HttpResponseBadRequest('Unsupported QR code type.')

    try:
        import qrcode
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=4,
        )
        qr.add_data(qr_target_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color='#0F172A', back_color='#FFFFFF')
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        response = HttpResponse(buf.getvalue(), content_type='image/png')
        if request.GET.get('download') == '1':
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response
    except ImportError:
        # Graceful SVG placeholder if qrcode package isn't installed
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="240" viewBox="0 0 240 240">'
            '<rect width="240" height="240" fill="#ffffff" stroke="#e2e8f0"/>'
            '<text x="120" y="115" text-anchor="middle" font-family="sans-serif" font-size="13" fill="#334155">'
            'Install qrcode package</text>'
            '<text x="120" y="135" text-anchor="middle" font-family="sans-serif" font-size="11" fill="#64748b">'
            'for PNG export</text></svg>'
        )
        return HttpResponse(svg, content_type='image/svg+xml')


# ---------------------------------------------------------------------------
# Public Customer-Facing Printed Menu Card Booklet
# ---------------------------------------------------------------------------

CARDS_PER_PAGE = 4

# Each theme: its template, and a rotating list of page-flip effects + color palettes.
CARD_THEMES = {
    PublicMenuThemeSelection.THEME_CLASSIC_GREEN: {
        'template': 'public/themes/card_classic.html',
        'effects': ['book', 'flipy', 'fold', 'stack'],
        'palettes': [
            {'bg': '#FAF6EE', 'primary': '#1F4532', 'accent': '#C59B43'},  # green & gold
        ],
    },
    PublicMenuThemeSelection.THEME_STREET_FLYER: {
        'template': 'public/themes/card_street.html',
        'effects': ['stack', 'slide', 'flipy', 'reveal'],
        'palettes': [
            {'bg': '#0A0A0A', 'primary': '#FACC15', 'accent': '#EF4444'},
        ],
    },
    PublicMenuThemeSelection.THEME_DARK_BISTRO: {
        'template': 'public/themes/card_bistro.html',
        'effects': ['reveal', 'fold', 'slide', 'book'],
        'palettes': [
            {'bg': '#1C1C1E', 'primary': '#F97316', 'accent': '#FFFFFF'},
        ],
    },
}


def _category_cover(category, items):
    """Category.image first, else the first item image found in that category."""
    if category.image:
        return category.image_url
    for item in items:
        if item.image:
            return item.image_url
    return None


class MenuPageBlock:
    """Represents a category slice/block on a specific menu page."""

    def __init__(self, category, items, display_name, display_image):
        self.category = category
        self.items = items
        self.page_items = items  # backward compatibility for templates
        self.display_name = display_name
        self.name = display_name  # backward compatibility for templates
        self.display_image = display_image

    @property
    def weight(self):
        # 1 (heading/spacing) + len(items), minimum weight 3
        return max(1 + len(self.items), 3)

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)

    def __repr__(self):
        return f"<MenuPageBlock: {self.display_name} ({len(self.items)} items, weight {self.weight})>"


def paginate_menu_blocks(categories, max_page_weight=20, max_blocks_per_page=4, max_items_per_block=12):
    """
    Pack active categories and their available items into pages based on weights.
    - Block weight = max(1 + len(items), 3)
    - Packs blocks while current_weight + block_weight <= max_page_weight and len(page) < max_blocks_per_page
    - Automatically splits large categories (> max_items_per_block) across chunks with '(Cont.)'
    - Automatically skips categories with 0 available items
    """
    blocks = []
    for category in categories:
        items = getattr(category, 'available_items', None)
        if items is None:
            items = list(
                category.items.filter(
                    availability_status=MenuItem.STATUS_AVAILABLE
                ).order_by('display_order', 'name')
            )
        else:
            items = list(items)

        if not items:
            continue

        cover_image = _category_cover(category, items)

        # Split large category if more than max_items_per_block fit on a fresh page
        if len(items) <= max_items_per_block:
            blocks.append(MenuPageBlock(category, items, category.name, cover_image))
        else:
            for chunk_idx, i in enumerate(range(0, len(items), max_items_per_block)):
                chunk_items = items[i:i + max_items_per_block]
                disp_name = (
                    category.name
                    if chunk_idx == 0
                    else f"{category.name} (Cont.)"
                )
                blocks.append(MenuPageBlock(category, chunk_items, disp_name, cover_image))

    pages = []
    current_page = []
    current_weight = 0

    for block in blocks:
        block_weight = block.weight
        if current_page and (
            current_weight + block_weight > max_page_weight
            or len(current_page) >= max_blocks_per_page
        ):
            pages.append(current_page)
            current_page = []
            current_weight = 0

        current_page.append(block)
        current_weight += block_weight

    if current_page:
        pages.append(current_page)

    return pages


@xframe_options_sameorigin
def public_menu(request, slug):
    if _rate_limit_exceeded(request, 'public-menu', limit=120):
        return JsonResponse(
            {'error': 'Too many requests. Please try again shortly.'},
            status=429,
            headers={'Retry-After': '60'},
        )
    restaurant = get_object_or_404(Restaurant, slug=slug)

    available_items_qs = MenuItem.objects.filter(
        availability_status=MenuItem.STATUS_AVAILABLE
    ).order_by('display_order', 'name')

    categories = (
        restaurant.categories.filter(is_active=True)
        .prefetch_related(
            Prefetch('items', queryset=available_items_qs, to_attr='available_items')
        )
        .order_by('display_order', 'name')
    )

    # Live theme preview via ?preview_theme=<key> without mutating the DB
    preview_theme = request.GET.get('preview_theme')
    selected_theme = (
        preview_theme
        if preview_theme in CARD_THEMES
        else restaurant.active_public_theme
    )
    if selected_theme in {
        'modern_delivery',
        'modern_minimal',
        'premium_restaurant',
    }:
        selected_theme = PublicMenuThemeSelection.THEME_CLASSIC_GREEN
    elif selected_theme not in CARD_THEMES:
        selected_theme = PublicMenuThemeSelection.THEME_CLASSIC_GREEN
    cfg = CARD_THEMES[selected_theme]

    pages = paginate_menu_blocks(categories)

    return render(request, cfg['template'], {
        'restaurant': restaurant,
        'pages': pages,
        'total_pages': len(pages),
        'is_single_page': len(pages) <= 1,
        'selected_theme': selected_theme,
        'is_preview': preview_theme in CARD_THEMES,
    })


# ═══════════════════════════════════════════════════════════════
# ORDERS & WHATSAPP MANAGEMENT
# ═══════════════════════════════════════════════════════════════


def _local_pkt_date_bounds():
    """Return local (Asia/Karachi) today date and aware [start, end) day bounds."""
    local_now = timezone.localtime(timezone.now())
    today = timezone.localdate(local_now)
    current_tz = timezone.get_current_timezone()
    today_start = timezone.make_aware(datetime.combine(today, dt_time.min), current_tz)
    today_end = today_start + timedelta(days=1)
    return today, today_start, today_end


@login_required
def order_list(request):
    """
    Dedicated Multi-Tenant Orders Dashboard.
    Consistent local/PKT date filtering across KPI counters, status tabs, and table rows.
    """
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        messages.info(request, "Please create a restaurant to view orders.")
        return redirect('menus:restaurant_create')

    base_qs = Order.objects.filter(restaurant=restaurant).prefetch_related('items')

    # Top KPI metrics (Local PKT timezone)
    _, today_start, today_end = _local_pkt_date_bounds()
    week_start = today_start - timedelta(days=7)
    orders_today_qs = base_qs.filter(
        created_at__gte=today_start,
        created_at__lt=today_end,
    )
    today_orders_count = orders_today_qs.count()
    today_revenue = (
        orders_today_qs.filter(
            status__in=[Order.STATUS_CONFIRMED, Order.STATUS_PREPARING, Order.STATUS_COMPLETED]
        ).aggregate(total=Sum('total_amount'))['total']
        or Decimal('0.00')
    )

    # Normalize & validate status and date_range filters
    valid_statuses = dict(Order.STATUS_CHOICES)
    raw_status = request.GET.get('status', 'all').lower().strip()
    current_status = raw_status if raw_status in valid_statuses else 'all'

    date_range = request.GET.get('date_range', 'today').lower().strip()
    if date_range not in ('today', 'week', 'all'):
        date_range = 'today'

    if date_range == 'today':
        date_scoped_qs = orders_today_qs
    elif date_range == 'week':
        date_scoped_qs = base_qs.filter(
            created_at__gte=week_start,
            created_at__lt=today_end,
        )
    else:
        date_scoped_qs = base_qs

    # Filter: Search query (Order Code, Customer Name, Phone, Address)
    q = request.GET.get('q', '').strip()
    filtered_base_qs = date_scoped_qs
    if q:
        filtered_base_qs = filtered_base_qs.filter(
            Q(order_code__icontains=q)
            | Q(customer_name__icontains=q)
            | Q(customer_phone__icontains=q)
            | Q(customer_address__icontains=q)
        )

    grouped_counts = {
        row['status']: row['total']
        for row in filtered_base_qs.values('status').annotate(total=Count('id'))
    }
    status_counts = {
        'all': sum(grouped_counts.values()),
        'pending': grouped_counts.get(Order.STATUS_PENDING, 0),
        'confirmed': grouped_counts.get(Order.STATUS_CONFIRMED, 0),
        'preparing': grouped_counts.get(Order.STATUS_PREPARING, 0),
        'completed': grouped_counts.get(Order.STATUS_COMPLETED, 0),
        'cancelled': grouped_counts.get(Order.STATUS_CANCELLED, 0),
    }

    pending_orders_count = date_scoped_qs.filter(status=Order.STATUS_PENDING).count()
    preparing_orders_count = date_scoped_qs.filter(
        status__in=[Order.STATUS_CONFIRMED, Order.STATUS_PREPARING]
    ).count()
    all_pending_orders_count = base_qs.filter(status=Order.STATUS_PENDING).count()
    older_pending_orders_count = max(0, all_pending_orders_count - pending_orders_count)

    orders = filtered_base_qs
    if current_status != 'all':
        orders = orders.filter(status=current_status)

    # Attach WhatsApp instant reply links
    for order in orders:
        order.whatsapp_reply_url = build_whatsapp_reply_url(order)

    latest_order = base_qs.order_by('-id').first()
    latest_id = latest_order.id if latest_order else 0

    context = {
        'restaurant': restaurant,
        'orders': orders,
        'today_orders_count': today_orders_count,
        'pending_orders_count': pending_orders_count,
        'all_pending_orders_count': all_pending_orders_count,
        'older_pending_orders_count': older_pending_orders_count,
        'preparing_orders_count': preparing_orders_count,
        'today_revenue': today_revenue,
        'current_status': current_status,
        'date_range': date_range,
        'q': q,
        'status_counts': status_counts,
        'status_choices': Order.STATUS_CHOICES,
        'latest_id': latest_id,
    }
    return render(request, 'dashboard/orders.html', context)


@login_required
@require_POST
def order_status_update(request, order_id):
    """
    Updates order status with strict multi-tenant validation.
    Supports both traditional POST redirect and asynchronous AJAX requests.
    """
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return JsonResponse({'error': 'No active restaurant'}, status=400)

    # Multi-tenant scoping: order must belong to the active restaurant owned by the user
    order = get_object_or_404(Order, pk=order_id, restaurant=restaurant)

    new_status = request.POST.get('status', '').strip().lower()
    try:
        update_order_status(order, new_status)
        messages.success(
            request,
            f"Order #{order.order_code} status updated to {order.get_status_display()}."
        )
    except ValueError as e:
        messages.error(request, str(e))
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'error': str(e)}, status=400)

    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({
            'success': True,
            'order_id': order.id,
            'order_code': order.order_code,
            'status': order.status,
            'status_display': order.get_status_display(),
            'whatsapp_reply_url': build_whatsapp_reply_url(order),
        })

    next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or 'menus:order_list'
    return redirect(next_url)


@login_required
def order_poll(request):
    """
    Lightweight 12-second polling endpoint returning pending count, KPI stats,
    and notification details for newly arrived pending orders.
    """
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        return JsonResponse({
            'pending_count': 0,
            'has_new': False,
            'latest_id': 0,
            'latest_pending_order': None,
            'new_order': None,
        })

    try:
        since_id = max(int(request.GET.get('since_id', 0) or 0), 0)
    except ValueError:
        return JsonResponse({'error': 'Invalid since_id'}, status=400)

    _, today_start, today_end = _local_pkt_date_bounds()
    base_qs = Order.objects.filter(restaurant=restaurant)
    orders_today_qs = base_qs.filter(
        created_at__gte=today_start,
        created_at__lt=today_end,
    )

    pending_count = base_qs.filter(status=Order.STATUS_PENDING).count()
    today_orders_count = orders_today_qs.count()
    preparing_orders_count = base_qs.filter(
        status__in=[Order.STATUS_CONFIRMED, Order.STATUS_PREPARING]
    ).count()
    today_revenue = float(
        orders_today_qs.filter(
            status__in=[Order.STATUS_CONFIRMED, Order.STATUS_PREPARING, Order.STATUS_COMPLETED]
        ).aggregate(total=Sum('total_amount'))['total']
        or Decimal('0.00')
    )

    latest_order = base_qs.order_by('-id').first()
    latest_id = latest_order.id if latest_order else 0
    latest_pending_order = base_qs.filter(
        status=Order.STATUS_PENDING,
    ).order_by('-id').first()
    new_order = base_qs.filter(
        id__gt=since_id,
        status=Order.STATUS_PENDING,
    ).order_by('-id').first()

    has_new = False
    if since_id and latest_id > since_id:
        has_new = True

    def serialize_order(order):
        if not order:
            return None
        return {
            'id': order.id,
            'order_code': order.order_code,
            'customer_name': order.customer_name,
            'order_type': order.get_order_type_display(),
            'total_amount': format(order.total_amount, '.2f'),
        }

    return JsonResponse({
        'pending_count': pending_count,
        'today_count': today_orders_count,
        'preparing_count': preparing_orders_count,
        'today_revenue': today_revenue,
        'latest_id': latest_id,
        'has_new': has_new,
        'latest_pending_order': serialize_order(latest_pending_order),
        'new_order': serialize_order(new_order),
    })


@login_required
@require_POST
def order_simulate(request):
    """
    Creates a realistic simulated WhatsApp Order using available dishes from
    the active restaurant to test the complete flow before connecting Meta Cloud API.
    """
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        messages.error(request, "No active restaurant found.")
        return redirect('menus:dashboard_overview')

    # Find available dishes in this restaurant
    available_items = list(
        MenuItem.objects.filter(
            restaurant=restaurant,
            availability_status=MenuItem.STATUS_AVAILABLE,
        )
    )

    items_payload = []
    if available_items:
        # Pick 1 to 3 items
        chosen_items = random.sample(
            available_items, min(len(available_items), random.randint(1, 3))
        )
        for it in chosen_items:
            items_payload.append({
                'menu_item_id': it.id,
                'quantity': random.randint(1, 3),
            })
    else:
        # Fallback items if restaurant has not populated menu yet
        items_payload = [
            {'name': 'Crispy Zinger Burger', 'unit_price': Decimal('550.00'), 'quantity': 2},
            {'name': 'Loaded Street Fries', 'unit_price': Decimal('300.00'), 'quantity': 1},
        ]

    SAMPLE_CUSTOMERS = [
        ("Hamza Khan", "0300-8472910", "House 42, Street 8, Phase 5, DHA, Lahore"),
        ("Ayesha Malik", "0321-9988221", "Flat 304, Clifton Block 2, Karachi"),
        ("Bilal Ahmed", "0333-5123984", "Sector F-7/2, Street 14, Islamabad"),
        ("Zainab Raza", "0345-4421190", "Model Town Block C, Lahore"),
        ("Usman Tariq", "0312-7766554", "Gulshan-e-Iqbal Block 13-D, Karachi"),
    ]
    SAMPLE_NOTES = [
        "Please send extra garlic mayo and chili sauce sachets.",
        "Kindly ring the bell twice and leave at the door.",
        "Add extra cheese and make it spicy please!",
        "Table #4 — dining with family.",
        "",
    ]
    ORDER_TYPES = [
        Order.TYPE_DELIVERY,
        Order.TYPE_DELIVERY,
        Order.TYPE_DINE_IN,
        Order.TYPE_TAKEAWAY,
    ]

    cust_name, cust_phone, cust_address = random.choice(SAMPLE_CUSTOMERS)
    order_type = random.choice(ORDER_TYPES)
    notes = random.choice(SAMPLE_NOTES)
    external_msg_id = f"wamid.sim_{uuid.uuid4().hex[:14]}"

    order = create_order(
        restaurant=restaurant,
        customer_name=cust_name,
        customer_phone=cust_phone,
        items_payload=items_payload,
        order_type=order_type,
        customer_address=cust_address,
        notes=notes,
        source=Order.SOURCE_WHATSAPP_BOT,
        external_message_id=external_msg_id,
    )

    messages.success(
        request,
        f"Simulated WhatsApp Order #{order.order_code} received from {order.customer_name} (PKR {order.total_amount:,.2f})!"
    )
    return redirect('menus:order_list')


# ═══════════════════════════════════════════════════════════════
# META WHATSAPP CLOUD API WEBHOOK & SETUP
# ═══════════════════════════════════════════════════════════════


@csrf_exempt
def whatsapp_webhook(request):
    """
    Meta WhatsApp Cloud API (v25.0) Webhook Endpoint.
    - GET: Verifies hub.mode == 'subscribe' & hub.verify_token, echoes hub.challenge.
    - POST: Parses incoming messages, maps phone_number_id strictly to owning restaurant,
            ignores status delivery receipts, and executes the interactive ordering bot.
    """
    if request.method == 'GET':
        mode = request.GET.get('hub.mode', '')
        token = request.GET.get('hub.verify_token', '')
        challenge = request.GET.get('hub.challenge', '')
        configured_token = os.environ.get('WHATSAPP_VERIFY_TOKEN', '')
        token_matches = bool(token) and (
            WhatsAppConfig.objects.filter(verify_token=token).exists()
            or (
                bool(configured_token)
                and hmac.compare_digest(token, configured_token)
            )
        )
        if mode == 'subscribe' and token_matches:
            return HttpResponse(challenge, content_type='text/plain', status=200)
        return HttpResponse('Forbidden', content_type='text/plain', status=403)

    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    app_secret = os.environ.get('WHATSAPP_APP_SECRET', '').strip()
    if app_secret:
        supplied_signature = request.headers.get('X-Hub-Signature-256', '')
        expected_signature = 'sha256=' + hmac.new(
            app_secret.encode('utf-8'),
            request.body,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(supplied_signature, expected_signature):
            return JsonResponse({'error': 'Invalid webhook signature.'}, status=403)

    if _rate_limit_exceeded(request, 'whatsapp-webhook', limit=120):
        return JsonResponse(
            {'error': 'Too many webhook requests.'},
            status=429,
            headers={'Retry-After': '60'},
        )

    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'error': 'Invalid webhook payload.'}, status=400)

    base_url = request.build_absolute_uri('/')[:-1]

    for entry in payload.get('entry', []):
        if not isinstance(entry, dict):
            continue
        for change in entry.get('changes', []):
            if not isinstance(change, dict):
                continue
            value = change.get('value', {})
            if not isinstance(value, dict):
                continue
            messages_list = value.get('messages')
            if not messages_list:
                # Ignore status delivery/read receipts and non-message events
                continue

            metadata = value.get('metadata', {})
            phone_number_id = (metadata.get('phone_number_id') or '').strip()
            if not phone_number_id:
                continue

            contacts_map = {}
            for contact in value.get('contacts') or []:
                if not isinstance(contact, dict):
                    continue
                profile_name = (contact.get('profile') or {}).get('name', '')
                for contact_id in (contact.get('wa_id'), contact.get('user_id')):
                    if contact_id:
                        contacts_map[str(contact_id)] = profile_name

            for msg in messages_list:
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get('id', '')
                raw_sender = msg.get('from') or msg.get('from_user_id') or ''
                sender_is_user_id = not bool(msg.get('from')) and bool(msg.get('from_user_id'))
                if not raw_sender:
                    contact_user = next(
                        (
                            contact.get('user_id')
                            for contact in value.get('contacts') or []
                            if isinstance(contact, dict) and contact.get('user_id')
                        ),
                        '',
                    )
                    raw_sender = contact_user
                    sender_is_user_id = bool(contact_user)
                sender = normalize_whatsapp_recipient(raw_sender, sender_is_user_id)
                if not sender:
                    continue
                sender_name = contacts_map.get(str(raw_sender), '')
                msg_type = msg.get('type', '')
                msg_payload = ''

                if msg_type == 'text':
                    msg_payload = msg.get('text', {}).get('body', '')
                elif msg_type == 'interactive':
                    inter = msg.get('interactive', {})
                    itype = inter.get('type', '')
                    if itype == 'button_reply':
                        msg_payload = inter.get('button_reply', {}).get('id', '')
                    elif itype == 'list_reply':
                        msg_payload = inter.get('list_reply', {}).get('id', '')
                elif msg_type == 'button':
                    msg_payload = (
                        msg.get('button', {}).get('payload')
                        or msg.get('button', {}).get('text', '')
                    )

                configs = list(
                    WhatsAppConfig.objects.select_related('restaurant')
                    .filter(phone_number_id=phone_number_id, is_enabled=True)
                    .order_by('restaurant_id')
                )
                if not configs:
                    continue

                text = msg_payload.strip() if msg_type == 'text' else ''
                parts = text.split(maxsplit=1)
                is_restaurant_greeting = (
                    len(parts) == 2
                    and parts[0].lower() in {'hi', 'hello', 'hey'}
                )
                config = None
                needs_restaurant_choice = False
                if is_restaurant_greeting:
                    config = next(
                        (
                            candidate for candidate in configs
                            if candidate.restaurant.slug.casefold() == parts[1].strip().casefold()
                        ),
                        None,
                    )
                    if config is None:
                        config = configs[0]
                        needs_restaurant_choice = True
                else:
                    existing_session = (
                        WhatsAppSession.objects.select_related(
                            'restaurant__whatsapp_config'
                        )
                        .filter(
                            customer_phone=sender,
                            restaurant__whatsapp_config__phone_number_id=phone_number_id,
                            restaurant__whatsapp_config__is_enabled=True,
                        )
                        .order_by('-updated_at')
                        .first()
                    )
                    if existing_session:
                        config = existing_session.restaurant.whatsapp_config
                    elif len(configs) == 1:
                        config = configs[0]
                    else:
                        config = configs[0]
                        needs_restaurant_choice = True

                if msg_id:
                    try:
                        with transaction.atomic():
                            ProcessedWebhookMessage.objects.create(
                                message_id=msg_id,
                                phone_number_id=phone_number_id,
                            )
                    except IntegrityError:
                        logger.info('[WhatsApp Webhook] Duplicate message ignored: %s', msg_id)
                        continue

                try:
                    if needs_restaurant_choice:
                        reply = (
                            f'Please send "Hi {config.restaurant.slug}" to choose '
                            'the restaurant menu you want to order from.'
                        )
                        send_text_message(config, sender, reply)
                    else:
                        handle_incoming_message(
                            config=config,
                            sender_phone=sender,
                            sender_name=sender_name,
                            msg_id=msg_id,
                            msg_type=msg_type,
                            msg_payload=msg_payload,
                            base_url=base_url,
                        )
                except Exception as exc:
                    if msg_id:
                        ProcessedWebhookMessage.objects.filter(message_id=msg_id).delete()
                    logger.exception(
                        '[WhatsApp Webhook] Unhandled error for msg %s: %s',
                        msg_id,
                        exc,
                    )
                    return JsonResponse(
                        {'error': 'Webhook message processing failed.'},
                        status=500,
                    )

    return JsonResponse({'status': 'ok'}, status=200)


@login_required
def whatsapp_setup(request):
    """
    Dedicated WhatsApp Cloud API Configuration & Testing Page for active restaurant.
    """
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        messages.info(request, 'Please create a restaurant first to configure WhatsApp.')
        return redirect('menus:restaurant_create')

    config, _ = WhatsAppConfig.objects.get_or_create(restaurant=restaurant)

    if request.method == 'POST':
        form = WhatsAppConfigForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            messages.success(request, f'WhatsApp settings saved for {restaurant.name}.')
            return redirect('menus:whatsapp_setup')
    else:
        form = WhatsAppConfigForm(instance=config)

    test_result = request.session.pop('wa_test_result', None)
    webhook_url = request.build_absolute_uri(reverse('menus:whatsapp_webhook'))

    return render(request, 'dashboard/whatsapp_setup.html', {
        'restaurant': restaurant,
        'config': config,
        'form': form,
        'has_saved_token': bool(config.access_token),
        'webhook_url': webhook_url,
        'test_result': test_result,
        'active_sessions_count': restaurant.whatsapp_sessions.count(),
    })


@login_required
@require_POST
def whatsapp_test_message(request):
    """
    Fires a live test message via Meta WhatsApp Cloud API to verify Phone Number ID
    and Access Token validity directly from the dashboard.
    """
    restaurant = _get_active_restaurant(request)
    if not restaurant:
        messages.error(request, 'No active restaurant found.')
        return redirect('menus:dashboard_overview')

    config, _ = WhatsAppConfig.objects.get_or_create(restaurant=restaurant)
    recipient = normalize_phone(request.POST.get('recipient_phone', ''))
    if not recipient:
        messages.error(request, 'Please enter a valid recipient WhatsApp number (e.g. 923001234567).')
        return redirect('menus:whatsapp_setup')

    custom_text = (request.POST.get('test_message') or '').strip()
    if not custom_text:
        custom_text = (
            f'Hello from *{restaurant.name}* via MenuFlow WhatsApp Cloud API ({config.api_version})! '
            f'Your bot connection is active.'
        )

    result = send_text_message(config, recipient, custom_text)
    request.session['wa_test_result'] = {
        'ok': result['ok'],
        'status_code': result['status_code'],
        'recipient': recipient,
        'response': json.dumps(result['data'], indent=2) if result['data'] else '',
        'error': result['error'],
    }
    if result['ok']:
        messages.success(request, f'Test WhatsApp message sent to +{recipient}!')
    else:
        messages.error(request, f'Meta API Error: {result["error"]}')

    return redirect('menus:whatsapp_setup')


