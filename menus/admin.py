from django.contrib import admin
from .models import (
    DashboardThemeSelection,
    MenuCategory,
    MenuItem,
    Order,
    OrderItem,
    PublicMenuThemeSelection,
    Restaurant,
    WhatsAppConfig,
    WhatsAppSession,
)


@admin.register(Restaurant)
class RestaurantAdmin(admin.ModelAdmin):
    list_display = ('name', 'owner', 'slug', 'contact_number', 'updated_at')
    prepopulated_fields = {'slug': ('name',)}
    search_fields = ('name', 'slug', 'address', 'owner__username', 'owner__email')


@admin.register(MenuCategory)
class MenuCategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'restaurant', 'display_order', 'is_active')
    list_filter = ('restaurant', 'is_active')
    ordering = ('restaurant', 'display_order', 'name')


@admin.register(MenuItem)
class MenuItemAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'restaurant',
        'category',
        'regular_price',
        'discount_price',
        'availability_status',
        'is_popular',
    )
    list_filter = ('restaurant', 'category', 'availability_status', 'is_veg', 'is_spicy', 'is_popular')
    search_fields = ('name', 'description')


@admin.register(PublicMenuThemeSelection)
class PublicMenuThemeSelectionAdmin(admin.ModelAdmin):
    list_display = ('restaurant', 'theme', 'updated_at')


@admin.register(DashboardThemeSelection)
class DashboardThemeSelectionAdmin(admin.ModelAdmin):
    list_display = ('workspace_key', 'theme', 'color_type', 'updated_at')


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    fields = ('item_name', 'unit_price', 'quantity', 'line_total', 'menu_item')
    readonly_fields = ('item_name', 'unit_price', 'line_total')


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        'order_code',
        'restaurant',
        'customer_name',
        'customer_phone',
        'order_type',
        'source',
        'status',
        'total_amount',
        'created_at',
    )
    list_filter = ('restaurant', 'status', 'order_type', 'source', 'created_at')
    search_fields = (
        'order_code',
        'customer_name',
        'customer_phone',
        'customer_address',
        'external_message_id',
    )
    readonly_fields = ('order_code', 'created_at', 'confirmed_at', 'completed_at')
    inlines = [OrderItemInline]


@admin.register(OrderItem)
class OrderItemAdmin(admin.ModelAdmin):
    list_display = ('order', 'item_name', 'unit_price', 'quantity', 'line_total')
    list_filter = ('order__restaurant',)
    search_fields = ('item_name', 'order__order_code', 'order__customer_name')


@admin.register(WhatsAppConfig)
class WhatsAppConfigAdmin(admin.ModelAdmin):
    list_display = ('restaurant', 'is_enabled', 'phone_number_id', 'waba_id', 'api_version', 'updated_at')
    list_filter = ('is_enabled', 'api_version')
    search_fields = ('restaurant__name', 'phone_number_id', 'waba_id')


@admin.register(WhatsAppSession)
class WhatsAppSessionAdmin(admin.ModelAdmin):
    list_display = ('restaurant', 'customer_phone', 'customer_name', 'state', 'order_type', 'updated_at')
    list_filter = ('restaurant', 'state', 'order_type')
    search_fields = ('customer_phone', 'customer_name', 'last_message_id')


