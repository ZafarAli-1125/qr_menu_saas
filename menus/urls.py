from django.urls import path
from . import views

app_name = 'menus'

urlpatterns = [
    # Authentication
    path('accounts/login/', views.login_view, name='login'),
    path('accounts/signup/', views.signup_view, name='signup'),
    path('accounts/logout/', views.logout_view, name='logout'),

    # Root & Admin Dashboard
    path('', views.dashboard_overview, name='home'),
    path('dashboard/', views.dashboard_overview, name='dashboard_overview'),
    path('dashboard/switch/<int:restaurant_id>/', views.switch_restaurant, name='switch_restaurant'),

    # Restaurant Profile Management
    path('dashboard/restaurants/', views.restaurant_list, name='restaurant_list'),
    path('dashboard/restaurants/new/', views.restaurant_create, name='restaurant_create'),
    path('dashboard/restaurants/profile/', views.restaurant_profile, name='restaurant_profile'),
    path('dashboard/restaurants/<int:pk>/edit/', views.restaurant_edit, name='restaurant_edit'),
    path('dashboard/restaurants/<int:pk>/delete/', views.restaurant_delete, name='restaurant_delete'),

    # Menu Categories Management
    path('dashboard/categories/', views.category_list, name='category_list'),
    path('dashboard/categories/new/', views.category_create, name='category_create'),
    path('dashboard/categories/<int:pk>/edit/', views.category_edit, name='category_edit'),
    path('dashboard/categories/<int:pk>/delete/', views.category_delete, name='category_delete'),

    # Menu Items Management
    path('dashboard/items/', views.item_list, name='item_list'),
    path('dashboard/items/new/', views.item_create, name='item_create'),
    path('dashboard/items/<int:pk>/edit/', views.item_edit, name='item_edit'),
    path('dashboard/items/<int:pk>/delete/', views.item_delete, name='item_delete'),
    path(
        'dashboard/items/<int:pk>/toggle-availability/',
        views.item_toggle_availability,
        name='item_toggle_availability',
    ),

    # Orders & WhatsApp Management
    path('dashboard/orders/', views.order_list, name='order_list'),
    path('dashboard/orders/<int:order_id>/status/', views.order_status_update, name='order_status_update'),
    path('dashboard/orders/poll/', views.order_poll, name='order_poll'),
    path('dashboard/orders/simulate/', views.order_simulate, name='order_simulate'),
    path('dashboard/whatsapp/', views.whatsapp_setup, name='whatsapp_setup'),
    path('dashboard/whatsapp/test/', views.whatsapp_test_message, name='whatsapp_test_message'),

    # Meta WhatsApp Cloud API Webhook
    path('webhooks/whatsapp/', views.whatsapp_webhook, name='whatsapp_webhook'),

    # Theme Settings (Public Menu & Admin Dashboard — Independent)
    path('dashboard/themes/public/', views.public_theme_settings, name='public_theme_settings'),
    path('dashboard/themes/dashboard/', views.dashboard_theme_settings, name='dashboard_theme_settings'),

    # QR Code & Public Link
    path('dashboard/qr/', views.qr_code_view, name='qr_code'),
    path('dashboard/qr-code/', views.qr_code_view, name='qr_code_legacy'),
    path('dashboard/qr-code/download/', views.qr_code_image, name='qr_code_image'),

    # Public Customer-Facing Digital QR Menu
    path('menu/<slug:slug>/', views.public_menu, name='public_menu'),
]
