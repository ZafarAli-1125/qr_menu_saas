import re
from urllib.parse import urljoin

from django.conf import settings
from django.db import models
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils.text import slugify

from .prism_themes import (
    COLOR_ARCTIC_MINT,
    COLOR_ELECTRIC_VIOLET,
    COLOR_FROST_SAPPHIRE,
    COLOR_GLACIER_INDIGO,
    COLOR_HYPER_CYAN,
    COLOR_MAGENTA_FLUX,
    COLOR_ROSE_QUARTZ,
    COLOR_SOLAR_AMBER,
    COLOR_VELVET_PLUM,
    DASHBOARD_COLOR_CHOICES,
    DASHBOARD_THEME_CHOICES,
    THEME_AURORA_FROST,
    THEME_CYBER_PRISM,
    THEME_SUNSET_QUARTZ,
    resolve_prism_preset,
)


def _resolve_media_url(field_file):
    """Return a clean image URL without duplicated Cloudinary or /media prefixes."""
    if not field_file:
        return ''

    raw_name = field_file.strip() if isinstance(field_file, str) else (getattr(field_file, 'name', '') or '').strip()
    if not raw_name:
        return ''

    http_matches = list(re.finditer(r'https?://\S+', raw_name))
    if http_matches:
        return http_matches[-1].group(0)

    cleaned_path = re.sub(r'^/?media/', '', raw_name)

    try:
        url = field_file.url
    except Exception:
        url = ''

    if url:
        nested_http = list(re.finditer(r'https?://\S+', url))
        if len(nested_http) > 1:
            return nested_http[-1].group(0)
        return url

    media_url = getattr(settings, 'MEDIA_URL', '/media/') or '/media/'
    normalized_base = media_url if media_url.endswith('/') else f'{media_url}/'
    return urljoin(normalized_base, cleaned_path.lstrip('/'))


class Restaurant(models.Model):
    """Core restaurant profile entity."""

    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='restaurants',
        blank=True,
        null=True,
    )
    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=170, unique=True, db_index=True)
    logo = models.ImageField(upload_to='restaurants/logos/', blank=True, null=True)
    cover_banner = models.ImageField(upload_to='restaurants/banners/', blank=True, null=True)
    description = models.TextField(blank=True)
    contact_number = models.CharField(max_length=40, blank=True)
    address = models.CharField(max_length=255, blank=True)
    opening_hours = models.CharField(
        max_length=150,
        blank=True,
        help_text='e.g. Mon–Sun: 11:00 AM – 11:30 PM',
    )

    # Social Media Links
    instagram_url = models.URLField(blank=True)
    facebook_url = models.URLField(blank=True)
    twitter_url = models.URLField(blank=True)
    website_url = models.URLField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name) or 'restaurant'
            slug = base_slug
            counter = 1
            while Restaurant.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f'{base_slug}-{counter}'
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)
        # Ensure a PublicMenuThemeSelection record always exists
        PublicMenuThemeSelection.objects.get_or_create(restaurant=self)

    def get_public_menu_url(self):
        return reverse('menus:public_menu', kwargs={'slug': self.slug})

    @property
    def logo_url(self):
        return _resolve_media_url(self.logo)

    @property
    def cover_banner_url(self):
        return _resolve_media_url(self.cover_banner)

    @property
    def active_public_theme(self):
        config = getattr(self, 'public_theme_config', None)
        if config:
            return config.theme
        return PublicMenuThemeSelection.THEME_CLASSIC_GREEN

    @property
    def social_links(self):
        links = []
        if self.instagram_url:
            links.append({'label': 'Instagram', 'key': 'instagram', 'url': self.instagram_url})
        if self.facebook_url:
            links.append({'label': 'Facebook', 'key': 'facebook', 'url': self.facebook_url})
        if self.twitter_url:
            links.append({'label': 'X / Twitter', 'key': 'twitter', 'url': self.twitter_url})
        if self.website_url:
            links.append({'label': 'Website', 'key': 'website', 'url': self.website_url})
        return links


class MenuCategory(models.Model):
    """Dynamic, database-driven menu category belonging to a restaurant."""

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='categories',
    )
    name = models.CharField(max_length=100)
    image = models.ImageField(
        upload_to='menu_categories/',
        blank=True,
        null=True,
        help_text='Optional. If empty, the first item image of this category is used.',
    )
    display_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['display_order', 'name']
        unique_together = ('restaurant', 'name')
        verbose_name_plural = 'Menu Categories'

    def __str__(self):
        return f'{self.restaurant.name} — {self.name}'

    @property
    def image_url(self):
        return _resolve_media_url(self.image)


class MenuItem(models.Model):
    """Individual food/beverage product belonging to a restaurant and category."""

    STATUS_AVAILABLE = 'available'
    STATUS_OUT_OF_STOCK = 'out_of_stock'
    AVAILABILITY_CHOICES = [
        (STATUS_AVAILABLE, 'Available'),
        (STATUS_OUT_OF_STOCK, 'Out of Stock'),
    ]

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='items',
    )
    category = models.ForeignKey(
        MenuCategory,
        on_delete=models.CASCADE,
        related_name='items',
    )
    image = models.ImageField(upload_to='menu_items/', blank=True, null=True)
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    regular_price = models.DecimalField(max_digits=10, decimal_places=2)
    discount_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        null=True,
    )

    # Product Badges
    is_veg = models.BooleanField(default=False, verbose_name='Veg Badge')
    is_spicy = models.BooleanField(default=False, verbose_name='Spicy Badge')
    is_popular = models.BooleanField(default=False, verbose_name='Popular Badge')

    availability_status = models.CharField(
        max_length=20,
        choices=AVAILABILITY_CHOICES,
        default=STATUS_AVAILABLE,
    )
    display_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['category__display_order', 'display_order', 'name']

    def __str__(self):
        return f'{self.name} ({self.restaurant.name})'

    @property
    def image_url(self):
        return _resolve_media_url(self.image)

    @property
    def is_available(self):
        return self.availability_status == self.STATUS_AVAILABLE

    @property
    def has_discount(self):
        return (
            self.discount_price is not None
            and self.discount_price > 0
            and self.discount_price < self.regular_price
        )

    @property
    def effective_price(self):
        if self.has_discount:
            return self.discount_price
        return self.regular_price

    @property
    def discount_percentage(self):
        if self.has_discount and self.regular_price > 0:
            pct = ((self.regular_price - self.discount_price) / self.regular_price) * 100
            return int(round(pct))
        return 0


class PublicMenuThemeSelection(models.Model):
    """Stores the selected public QR menu card theme for a restaurant."""

    THEME_CLASSIC_GREEN = 'classic_green'
    THEME_STREET_FLYER = 'street_flyer'
    THEME_DARK_BISTRO = 'dark_bistro'

    THEME_CHOICES = [
        (THEME_CLASSIC_GREEN, 'Classic Printed Card'),
        (THEME_STREET_FLYER, 'Street Food Flyer'),
        (THEME_DARK_BISTRO, 'Dark Bistro Poster'),
    ]

    restaurant = models.OneToOneField(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='public_theme_config',
    )
    theme = models.CharField(
        max_length=40,
        choices=THEME_CHOICES,
        default=THEME_CLASSIC_GREEN,
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Public Menu Theme Selection'
        verbose_name_plural = 'Public Menu Theme Selections'

    def __str__(self):
        return f'{self.restaurant.name} -> {self.get_theme_display()}'


class DashboardThemeSelection(models.Model):
    """
    Stores the admin dashboard Glassy Prism theme & color tint independently
    of any restaurant's public menu theme.
    """

    THEME_AURORA_FROST = THEME_AURORA_FROST
    THEME_CYBER_PRISM = THEME_CYBER_PRISM
    THEME_SUNSET_QUARTZ = THEME_SUNSET_QUARTZ

    COLOR_GLACIER_INDIGO = COLOR_GLACIER_INDIGO
    COLOR_ARCTIC_MINT = COLOR_ARCTIC_MINT
    COLOR_FROST_SAPPHIRE = COLOR_FROST_SAPPHIRE
    COLOR_ELECTRIC_VIOLET = COLOR_ELECTRIC_VIOLET
    COLOR_HYPER_CYAN = COLOR_HYPER_CYAN
    COLOR_MAGENTA_FLUX = COLOR_MAGENTA_FLUX
    COLOR_ROSE_QUARTZ = COLOR_ROSE_QUARTZ
    COLOR_SOLAR_AMBER = COLOR_SOLAR_AMBER
    COLOR_VELVET_PLUM = COLOR_VELVET_PLUM

    THEME_CHOICES = DASHBOARD_THEME_CHOICES
    COLOR_TYPE_CHOICES = DASHBOARD_COLOR_CHOICES

    workspace_key = models.CharField(max_length=50, unique=True, default='default')
    theme = models.CharField(
        max_length=40,
        choices=THEME_CHOICES,
        default=THEME_AURORA_FROST,
    )
    color_type = models.CharField(
        max_length=40,
        choices=COLOR_TYPE_CHOICES,
        default=COLOR_GLACIER_INDIGO,
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Dashboard Theme Selection'
        verbose_name_plural = 'Dashboard Theme Selections'

    def __str__(self):
        return (
            f'Dashboard ({self.workspace_key}) -> '
            f'{self.get_theme_display()} ({self.get_color_type_display()})'
        )

    @classmethod
    def get_active_config(cls):
        """
        Return the singleton dashboard theme config, normalizing any legacy or
        out-of-sync values to a valid Glassy Prism preset.
        """
        obj, _ = cls.objects.get_or_create(
            workspace_key='default',
            defaults={
                'theme': cls.THEME_AURORA_FROST,
                'color_type': cls.COLOR_GLACIER_INDIGO,
            },
        )
        resolved = resolve_prism_preset(obj.theme, obj.color_type)
        if obj.theme != resolved['theme'] or obj.color_type != resolved['color_type']:
            obj.theme = resolved['theme']
            obj.color_type = resolved['color_type']
            obj.save(update_fields=['theme', 'color_type', 'updated_at'])
        return obj

    @classmethod
    def get_active_theme(cls):
        return cls.get_active_config().theme


class Order(models.Model):
    """
    Multi-tenant Order entity strictly scoped to a Restaurant.
    Supports Meta WhatsApp Cloud API webhooks, web-menu orders, and manual orders.
    """

    TYPE_DELIVERY = 'delivery'
    TYPE_DINE_IN = 'dine_in'
    TYPE_TAKEAWAY = 'takeaway'

    ORDER_TYPE_CHOICES = [
        (TYPE_DELIVERY, 'Delivery'),
        (TYPE_DINE_IN, 'Dine-in'),
        (TYPE_TAKEAWAY, 'Takeaway'),
    ]

    SOURCE_WHATSAPP_BOT = 'whatsapp_bot'
    SOURCE_WHATSAPP_DIRECT = 'whatsapp_direct'
    SOURCE_WEB_MENU = 'web_menu'
    SOURCE_MANUAL = 'manual'

    SOURCE_CHOICES = [
        (SOURCE_WHATSAPP_BOT, 'WhatsApp Bot'),
        (SOURCE_WHATSAPP_DIRECT, 'WhatsApp Direct'),
        (SOURCE_WEB_MENU, 'Web Menu'),
        (SOURCE_MANUAL, 'Manual'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_CONFIRMED = 'confirmed'
    STATUS_PREPARING = 'preparing'
    STATUS_COMPLETED = 'completed'
    STATUS_CANCELLED = 'cancelled'

    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_CONFIRMED, 'Confirmed'),
        (STATUS_PREPARING, 'Preparing'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_CANCELLED, 'Cancelled'),
    ]

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='orders',
        db_index=True,
    )
    order_code = models.CharField(max_length=24, db_index=True)
    customer_name = models.CharField(max_length=120)
    customer_phone = models.CharField(max_length=150, db_index=True)
    order_type = models.CharField(
        max_length=20,
        choices=ORDER_TYPE_CHOICES,
        default=TYPE_DELIVERY,
    )
    customer_address = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    source = models.CharField(
        max_length=30,
        choices=SOURCE_CHOICES,
        default=SOURCE_WHATSAPP_BOT,
    )
    external_message_id = models.CharField(
        max_length=120,
        blank=True,
        null=True,
        db_index=True,
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    confirmed_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['restaurant', '-created_at']),
            models.Index(fields=['restaurant', 'status']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['restaurant', 'order_code'],
                name='unique_restaurant_order_code',
            ),
            models.UniqueConstraint(
                fields=['restaurant', 'external_message_id'],
                condition=models.Q(external_message_id__isnull=False),
                name='unique_restaurant_external_message_id',
            ),
        ]
        verbose_name = 'Order'
        verbose_name_plural = 'Orders'

    def __str__(self):
        return f'{self.order_code} — {self.customer_name} ({self.get_status_display()})'

    @property
    def items_summary(self):
        return ', '.join(f'{item.quantity}× {item.item_name}' for item in self.items.all())


class OrderItem(models.Model):
    """
    Snapshot Pattern: Freezes item name and unit price at time of order
    so future menu edits or dish deletions never corrupt past order records.
    """

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='items',
    )
    menu_item = models.ForeignKey(
        MenuItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    item_name = models.CharField(max_length=160)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField(default=1)
    line_total = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        verbose_name = 'Order Item'
        verbose_name_plural = 'Order Items'

    def __str__(self):
        return f'{self.quantity}× {self.item_name} @ {self.unit_price}'

    def save(self, *args, **kwargs):
        if not self.line_total:
            self.line_total = self.unit_price * self.quantity
        super().save(*args, **kwargs)


class WhatsAppConfig(models.Model):
    """
    Multi-tenant Meta WhatsApp Cloud API configuration scoped 1-to-1 with a Restaurant.
    Maps incoming webhooks via phone_number_id strictly to the owning restaurant.
    """

    restaurant = models.OneToOneField(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='whatsapp_config',
    )
    is_enabled = models.BooleanField(default=False)
    phone_number_id = models.CharField(
        max_length=64,
        blank=True,
        null=True,
        db_index=True,
    )
    waba_id = models.CharField(
        max_length=64,
        blank=True,
        help_text='WhatsApp Business Account / Messaging Account ID',
    )
    access_token = models.TextField(blank=True)
    verify_token = models.CharField(max_length=120, blank=True, default='')
    api_version = models.CharField(max_length=16, default='v25.0')
    welcome_message = models.TextField(
        blank=True,
        help_text='Optional custom greeting sent when customers say Hi or Menu.',
    )
    fallback_template_name = models.CharField(
        max_length=120,
        blank=True,
        default='',
        help_text='Optional approved Meta WhatsApp template used when the 24-hour customer service window is closed.',
    )
    fallback_template_language = models.CharField(max_length=16, blank=True, default='en')
    token_expires_at = models.DateTimeField(null=True, blank=True)
    token_refreshed_at = models.DateTimeField(null=True, blank=True)
    last_token_error = models.TextField(blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'WhatsApp Config'
        verbose_name_plural = 'WhatsApp Configs'

    def __str__(self):
        status = 'Enabled' if self.is_enabled else 'Disabled'
        return f'{self.restaurant.name} WhatsApp ({status})'

    def save(self, *args, **kwargs):
        if self.phone_number_id is not None and not self.phone_number_id.strip():
            self.phone_number_id = None
        elif self.phone_number_id:
            self.phone_number_id = self.phone_number_id.strip()
        super().save(*args, **kwargs)


class WhatsAppSession(models.Model):
    """
    Tracks conversational ordering state and cart per (restaurant, customer_phone).
    """

    STATE_IDLE = 'idle'
    STATE_SELECTING_CATEGORY = 'selecting_category'
    STATE_SELECTING_ITEM = 'selecting_item'
    STATE_CART_REVIEW = 'cart_review'
    STATE_SELECTING_ORDER_TYPE = 'selecting_order_type'
    STATE_AWAITING_ADDRESS = 'awaiting_address'
    STATE_AWAITING_CONFIRMATION = 'awaiting_confirmation'

    STATE_CHOICES = [
        (STATE_IDLE, 'Idle'),
        (STATE_SELECTING_CATEGORY, 'Selecting Category'),
        (STATE_SELECTING_ITEM, 'Selecting Item'),
        (STATE_CART_REVIEW, 'Cart Review'),
        (STATE_SELECTING_ORDER_TYPE, 'Selecting Order Type'),
        (STATE_AWAITING_ADDRESS, 'Awaiting Address / Table'),
        (STATE_AWAITING_CONFIRMATION, 'Awaiting Final Confirmation'),
    ]

    restaurant = models.ForeignKey(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='whatsapp_sessions',
    )
    customer_phone = models.CharField(max_length=150, db_index=True)
    customer_name = models.CharField(max_length=120, blank=True)
    state = models.CharField(max_length=32, choices=STATE_CHOICES, default=STATE_IDLE)
    selected_category_id = models.IntegerField(null=True, blank=True)
    order_type = models.CharField(max_length=20, default=Order.TYPE_DELIVERY)
    cart_json = models.JSONField(default=list, blank=True)
    conversation_history = models.JSONField(default=list, blank=True)
    last_bot_prompt = models.TextField(blank=True, default='')
    delivery_address = models.TextField(blank=True, default='')
    delivery_phone = models.CharField(max_length=32, blank=True, default='')
    last_message_id = models.CharField(max_length=120, blank=True)
    last_incoming_message_at = models.DateTimeField(null=True, blank=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('restaurant', 'customer_phone')
        ordering = ['-updated_at']
        verbose_name = 'WhatsApp Session'
        verbose_name_plural = 'WhatsApp Sessions'

    def __str__(self):
        return f'{self.restaurant.name} — {self.customer_phone} ({self.state})'


class ProcessedWebhookMessage(models.Model):
    """Records Meta message IDs already handled to make webhook retries safe."""

    message_id = models.CharField(max_length=255, unique=True)
    phone_number_id = models.CharField(max_length=64, blank=True)
    processed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-processed_at']
        verbose_name = 'Processed WhatsApp Webhook Message'
        verbose_name_plural = 'Processed WhatsApp Webhook Messages'