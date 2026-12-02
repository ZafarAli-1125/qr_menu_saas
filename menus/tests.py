import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from PIL import Image

from menus.ai_parser import parse_whatsapp_message, _normalise_result
from menus.models import (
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
from menus.services.order_service import (
    build_whatsapp_menu_url,
    create_order,
    normalize_phone,
    update_order_status,
)
from menus.services.whatsapp_service import (
    handle_incoming_message,
    is_customer_window_open,
    refresh_whatsapp_access_token,
    send_order_status_notification,
)
from menus.prism_themes import (
    COLOR_HYPER_CYAN,
    COLOR_SOLAR_AMBER,
    THEME_CYBER_PRISM,
    THEME_SUNSET_QUARTZ,
    resolve_prism_preset,
)

User = get_user_model()


class HealthEndpointTests(TestCase):
    def test_healthz_returns_ok_json(self):
        with override_settings(SECURE_SSL_REDIRECT=True):
            response = self.client.get(
                reverse('healthz'),
                HTTP_HOST='untrusted-monitor-host.example',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'ok'})


class QRMenuPlatformTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='owner',
            email='owner@example.com',
            password='Strong-password-123',
        )
        self.restaurant = Restaurant.objects.create(
            owner=self.user,
            name='Test Kitchen',
            slug='test-kitchen',
            description='Fresh seasonal dishes.',
            contact_number='+1 555 0100',
            address='123 Main St',
            opening_hours='9 AM - 10 PM',
        )
        self.category = MenuCategory.objects.create(
            restaurant=self.restaurant,
            name='Burgers',
            display_order=10,
        )
        self.item = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.category,
            name='Classic Burger',
            description='Aged cheddar and house sauce.',
            regular_price=Decimal('12.00'),
            discount_price=Decimal('9.50'),
            is_popular=True,
        )
        self.client.force_login(self.user)

    def test_public_menu_renders_all_three_themes(self):
        url = reverse('menus:public_menu', kwargs={'slug': self.restaurant.slug})
        for theme_key, _ in PublicMenuThemeSelection.THEME_CHOICES:
            PublicMenuThemeSelection.objects.update_or_create(
                restaurant=self.restaurant,
                defaults={'theme': theme_key},
            )
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'Test Kitchen')
            self.assertContains(response, 'Classic Burger')
            self.assertContains(response, 'PKR 9.50')
            self.assertNotContains(response, '$9.50')

    def test_dashboard_item_form_updates_prices(self):
        url = reverse('menus:item_edit', kwargs={'pk': self.item.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="regular_price"')
        self.assertContains(response, 'name="discount_price"')
        self.assertContains(response, 'type="number"')

        response = self.client.post(url, {
            'category': self.category.pk,
            'name': self.item.name,
            'description': self.item.description,
            'regular_price': '15.00',
            'discount_price': '12.50',
            'is_veg': '',
            'is_spicy': '',
            'is_popular': 'on',
            'availability_status': MenuItem.STATUS_AVAILABLE,
            'display_order': self.item.display_order,
        })
        self.assertRedirects(response, reverse('menus:item_list'))
        self.item.refresh_from_db()
        self.assertEqual(self.item.regular_price, Decimal('15.00'))
        self.assertEqual(self.item.discount_price, Decimal('12.50'))

    def test_dashboard_and_public_themes_are_independent(self):
        resp = self.client.post(reverse('menus:dashboard_theme_settings'), {
            'theme': DashboardThemeSelection.THEME_CYBER_PRISM,
            'color_type': DashboardThemeSelection.COLOR_HYPER_CYAN,
        })
        self.assertRedirects(resp, reverse('menus:dashboard_theme_settings'))
        self.client.post(reverse('menus:public_theme_settings'), {
            'theme': PublicMenuThemeSelection.THEME_DARK_BISTRO,
        })
        self.restaurant.refresh_from_db()
        config = DashboardThemeSelection.get_active_config()
        self.assertEqual(config.theme, DashboardThemeSelection.THEME_CYBER_PRISM)
        self.assertEqual(config.color_type, DashboardThemeSelection.COLOR_HYPER_CYAN)
        self.assertEqual(
            DashboardThemeSelection.get_active_theme(),
            DashboardThemeSelection.THEME_CYBER_PRISM,
        )
        self.assertEqual(
            self.restaurant.active_public_theme,
            PublicMenuThemeSelection.THEME_DARK_BISTRO,
        )

    def test_qr_page_exposes_public_and_whatsapp_links_with_white_qr_padding(self):
        response = self.client.get('/dashboard/qr/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'https://wa.me/15550100?text=Hi%20test-kitchen')
        self.assertContains(response, self.restaurant.get_public_menu_url())
        self.assertEqual(
            build_whatsapp_menu_url(self.restaurant),
            'https://wa.me/15550100?text=Hi%20test-kitchen',
        )

        for query in ({}, {'type': 'whatsapp'}):
            image_response = self.client.get(reverse('menus:qr_code_image'), query)
            self.assertEqual(image_response.status_code, 200)
            image = Image.open(BytesIO(image_response.content)).convert('RGB')
            self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(image.getpixel((5, 5)), (255, 255, 255))

    def test_glassy_prism_theme_page_persistence_and_all_routes_injection(self):
        themes_url = reverse('menus:dashboard_theme_settings')
        get_resp = self.client.get(themes_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'Glassy Prism — Aurora Frost')
        self.assertContains(get_resp, 'Glassy Prism — Cyber Prism')
        self.assertContains(get_resp, 'Glassy Prism — Sunset Quartz')
        self.assertContains(get_resp, 'data-color-swatch="solar_amber"')
        self.assertContains(get_resp, 'Save Dashboard Theme')
        self.assertContains(get_resp, 'data-mini-window')
        self.assertContains(get_resp, 'data-mini-sheen')
        self.assertNotContains(get_resp, 'Professional Light')
        self.assertNotContains(get_resp, 'Premium Dark')
        self.assertNotContains(get_resp, 'Modern Neutral')

        # Save Sunset Quartz + Solar Amber tint
        post_resp = self.client.post(themes_url, {
            'theme': DashboardThemeSelection.THEME_SUNSET_QUARTZ,
            'color_type': DashboardThemeSelection.COLOR_SOLAR_AMBER,
        }, follow=True)
        self.assertEqual(post_resp.status_code, 200)
        self.assertEqual(self.client.session.get('dashboard_theme'), DashboardThemeSelection.THEME_SUNSET_QUARTZ)
        self.assertEqual(self.client.session.get('dashboard_color_type'), DashboardThemeSelection.COLOR_SOLAR_AMBER)

        # Verify persistence across all core dashboard routes
        routes = [
            reverse('menus:dashboard_overview'),
            reverse('menus:restaurant_profile'),
            reverse('menus:restaurant_list'),
            reverse('menus:category_list'),
            reverse('menus:item_list'),
            reverse('menus:order_list'),
            reverse('menus:whatsapp_setup'),
            reverse('menus:public_theme_settings'),
            reverse('menus:qr_code'),
            themes_url,
        ]
        for route in routes:
            page = self.client.get(route)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, 'theme-glassy-prism theme-sunset_quartz prism-color-solar_amber')
            self.assertContains(page, 'data-dashboard-theme="sunset_quartz"')
            self.assertContains(page, 'data-prism-color="solar_amber"')
            self.assertContains(page, '--prism-bg:')
            self.assertContains(page, '--glass-surface: rgba(255, 255, 255, 0.30)')
            self.assertContains(page, '--glass-surface-elevated: rgba(255, 255, 255, 0.38)')
            self.assertContains(page, '--glass-border: rgba(255, 255, 255, 0.52)')
            self.assertContains(page, '--prism-accent: #b45309')

    def test_prism_glass_tokens_distinguish_dark_and_toned_warm_themes(self):
        cyber = resolve_prism_preset(THEME_CYBER_PRISM, COLOR_HYPER_CYAN)
        self.assertEqual(cyber['css_vars']['--glass-surface'], 'rgba(16, 22, 38, 0.38)')
        self.assertEqual(cyber['css_vars']['--glass-border'], 'rgba(255, 255, 255, 0.18)')
        self.assertIn('linear-gradient(145deg, #111a27', cyber['css_vars']['--prism-bg'])

        sunset = resolve_prism_preset(THEME_SUNSET_QUARTZ, COLOR_SOLAR_AMBER)
        self.assertEqual(sunset['css_vars']['--glass-surface'], 'rgba(255, 255, 255, 0.30)')
        self.assertIn('rgba(163, 139, 94, 0.18)', sunset['css_vars']['--prism-bg'])
        self.assertIn('linear-gradient(145deg, #dfdacf', sunset['css_vars']['--prism-bg'])

        response = self.client.post(reverse('menus:dashboard_theme_settings'), {
            'theme': THEME_CYBER_PRISM,
            'color_type': COLOR_HYPER_CYAN,
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get('dashboard_theme'), THEME_CYBER_PRISM)
        self.assertEqual(self.client.session.get('dashboard_color_type'), COLOR_HYPER_CYAN)
        self.assertContains(response, '--glass-surface: rgba(16, 22, 38, 0.38)')
        self.assertContains(response, '--glass-border: rgba(255, 255, 255, 0.18)')
        self.assertContains(response, '--sidebar-active-text: #93c5fd')

        # Verify QR image endpoint returns valid PNG bytes and overview contains QR container
        qr_img = self.client.get(reverse('menus:qr_code_image'))
        self.assertEqual(qr_img.status_code, 200)
        self.assertEqual(qr_img['Content-Type'], 'image/png')
        self.assertTrue(qr_img.content.startswith(b'\x89PNG'))

    def test_dashboard_theme_post_defaults_color_and_rejects_invalid_theme(self):
        themes_url = reverse('menus:dashboard_theme_settings')

        # Submitting theme without color_type snaps cleanly to theme default
        resp = self.client.post(themes_url, {
            'theme': DashboardThemeSelection.THEME_CYBER_PRISM,
        })
        self.assertRedirects(resp, themes_url)
        cfg = DashboardThemeSelection.get_active_config()
        self.assertEqual(cfg.theme, DashboardThemeSelection.THEME_CYBER_PRISM)
        self.assertEqual(cfg.color_type, DashboardThemeSelection.COLOR_ELECTRIC_VIOLET)

        # Invalid theme fails validation gracefully without overwriting saved config
        bad_resp = self.client.post(themes_url, {'theme': 'nonexistent_theme'})
        self.assertEqual(bad_resp.status_code, 200)
        cfg.refresh_from_db()
        self.assertEqual(cfg.theme, DashboardThemeSelection.THEME_CYBER_PRISM)

    def test_legacy_dashboard_theme_in_db_auto_normalizes_to_glassy_prism(self):
        DashboardThemeSelection.objects.update_or_create(
            workspace_key='default',
            defaults={'theme': 'premium_dark', 'color_type': 'glacier_indigo'},
        )
        # Clear color_type via raw update to mimic legacy row before migration
        DashboardThemeSelection.objects.filter(workspace_key='default').update(
            theme='premium_dark',
            color_type='',
        )
        cfg = DashboardThemeSelection.get_active_config()
        self.assertEqual(cfg.theme, DashboardThemeSelection.THEME_CYBER_PRISM)
        self.assertEqual(cfg.color_type, DashboardThemeSelection.COLOR_ELECTRIC_VIOLET)

    def test_old_public_theme_slug_falls_back_to_classic_template(self):
        PublicMenuThemeSelection.objects.filter(
            restaurant=self.restaurant
        ).update(theme='modern_delivery')
        url = reverse('menus:public_menu', kwargs={'slug': self.restaurant.slug})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'public/themes/card_classic.html')

    def test_category_and_item_crud(self):
        resp = self.client.post(reverse('menus:category_create'), {
            'name': 'Pizza',
            'display_order': 20,
            'is_active': True,
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(MenuCategory.objects.filter(restaurant=self.restaurant, name='Pizza').exists())

        toggle_url = reverse('menus:item_toggle_availability', kwargs={'pk': self.item.pk})
        self.client.post(toggle_url)
        self.item.refresh_from_db()
        self.assertEqual(self.item.availability_status, MenuItem.STATUS_OUT_OF_STOCK)

    def test_all_20_available_items_render_for_urban_bite_without_slicing(self):
        urban = Restaurant.objects.create(
            name='Urban Bite Express',
            slug='urban-bite-express',
        )
        category_names = ['Fast Food', 'Chinese', 'Deals', 'Drinks', 'BBQ & Grills']
        created_items = []
        for idx, cat_name in enumerate(category_names):
            cat = MenuCategory.objects.create(
                restaurant=urban,
                name=cat_name,
                display_order=(idx + 1) * 10,
            )
            for item_idx in range(4):
                created_items.append(
                    MenuItem.objects.create(
                        restaurant=urban,
                        category=cat,
                        name=f'{cat_name} Item {item_idx + 1}',
                        regular_price=Decimal('250.00'),
                        availability_status=MenuItem.STATUS_AVAILABLE,
                    )
                )

        url = reverse('menus:public_menu', kwargs={'slug': urban.slug})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        # 1. Every single available item is rendered with zero slicing
        self.assertEqual(len(created_items), 20)
        for item in created_items:
            self.assertContains(response, escape(item.name))

        # 2. Page packing: Page 1 has 4 categories x 4 items (weight 20), Page 2 has 5th category (4 items)
        pages = response.context['pages']
        self.assertEqual(len(pages), 2)
        total_rendered_items = sum(len(block.items) for page in pages for block in page)
        self.assertEqual(total_rendered_items, 20)

    def test_out_of_stock_items_excluded_from_public_menu(self):
        in_stock_item = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.category,
            name='Fresh Lemonade',
            regular_price=Decimal('5.00'),
            availability_status=MenuItem.STATUS_AVAILABLE,
        )
        out_of_stock_item = MenuItem.objects.create(
            restaurant=self.restaurant,
            category=self.category,
            name='Sold Out Milkshake',
            regular_price=Decimal('7.00'),
            availability_status=MenuItem.STATUS_OUT_OF_STOCK,
        )

        url = reverse('menus:public_menu', kwargs={'slug': self.restaurant.slug})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, in_stock_item.name)
        self.assertNotContains(response, out_of_stock_item.name)

    def test_categories_with_zero_available_items_are_skipped(self):
        empty_cat = MenuCategory.objects.create(
            restaurant=self.restaurant,
            name='Ghost Appetizers',
            display_order=50,
            is_active=True,
        )
        only_oos_cat = MenuCategory.objects.create(
            restaurant=self.restaurant,
            name='Sold Out Soups',
            display_order=60,
            is_active=True,
        )
        MenuItem.objects.create(
            restaurant=self.restaurant,
            category=only_oos_cat,
            name='OOS Tomato Soup',
            regular_price=Decimal('6.00'),
            availability_status=MenuItem.STATUS_OUT_OF_STOCK,
        )

        url = reverse('menus:public_menu', kwargs={'slug': self.restaurant.slug})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, empty_cat.name)
        self.assertNotContains(response, only_oos_cat.name)

    def test_mega_category_splits_across_pages_with_continuation(self):
        mega_cat = MenuCategory.objects.create(
            restaurant=self.restaurant,
            name='Specialty Pasta',
            display_order=5,
            is_active=True,
        )
        # Create 16 items for this category (exceeds max_items_per_block of 12)
        for i in range(16):
            MenuItem.objects.create(
                restaurant=self.restaurant,
                category=mega_cat,
                name=f'Pasta Dish #{i+1}',
                regular_price=Decimal('15.00'),
                availability_status=MenuItem.STATUS_AVAILABLE,
            )

        url = reverse('menus:public_menu', kwargs={'slug': self.restaurant.slug})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        # Assert continuation chunk is created
        self.assertContains(response, 'Specialty Pasta')
        self.assertContains(response, 'Specialty Pasta (Cont.)')

        # Assert all 16 items are present
        for i in range(16):
            self.assertContains(response, f'Pasta Dish #{i+1}')

    def test_interactive_touch_drag_3d_flip_engine_present_across_all_themes(self):
        cat2 = MenuCategory.objects.create(
            restaurant=self.restaurant,
            name='Desserts & Drinks',
            display_order=20,
        )
        for i in range(5):
            MenuItem.objects.create(
                restaurant=self.restaurant,
                category=cat2,
                name=f'Sweet Dish #{i+1}',
                regular_price=Decimal('8.00'),
                availability_status=MenuItem.STATUS_AVAILABLE,
            )

        for theme_key, _ in PublicMenuThemeSelection.THEME_CHOICES:
            url = f"{reverse('menus:public_menu', kwargs={'slug': self.restaurant.slug})}?preview_theme={theme_key}"
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

            # Check presence of 3D stage and physical lighting & shadows
            self.assertContains(response, 'perspective: 1800px')
            self.assertContains(response, 'flip-crease-shadow')
            self.assertContains(response, 'flip-sheen')
            self.assertContains(response, 'flip-drop-shadow')

            # Check interactive touch-drag engine functions
            self.assertContains(response, 'startDrag')
            self.assertContains(response, 'updateDrag')
            self.assertContains(response, 'endDrag')
            self.assertContains(response, 'animateFlipTo')

            # Check alternative button and arrow navigation controls
            self.assertContains(response, 'data-prev')
            self.assertContains(response, 'data-next')
            self.assertContains(response, 'page-current')


class AuthenticationTests(TestCase):
    def setUp(self):
        self.password = 'Strong-password-123'
        self.user = User.objects.create_user(
            username='existing-owner',
            email='existing@example.com',
            password=self.password,
        )

    def test_signup_creates_user_and_redirects_to_login(self):
        response = self.client.post(reverse('menus:signup'), {
            'full_name': 'New Owner',
            'email': 'new@example.com',
            'username': 'new-owner',
            'password': self.password,
            'confirm_password': self.password,
        })
        self.assertRedirects(response, reverse('menus:login'))
        created = User.objects.get(username='new-owner')
        self.assertEqual(created.get_full_name(), 'New Owner')
        self.assertTrue(created.check_password(self.password))

    def test_signup_rejects_duplicate_username_and_email(self):
        response = self.client.post(reverse('menus:signup'), {
            'full_name': 'Another Owner',
            'email': 'EXISTING@example.com',
            'username': 'existing-owner',
            'password': self.password,
            'confirm_password': self.password,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already')
        self.assertEqual(User.objects.count(), 1)

    def test_login_accepts_username_or_email_and_rejects_invalid_credentials(self):
        response = self.client.post(reverse('menus:login'), {
            'identifier': 'existing-owner',
            'password': self.password,
            'remember_me': 'on',
        })
        self.assertRedirects(response, reverse('menus:dashboard_overview'))
        self.client.post(reverse('menus:logout'))

        response = self.client.post(reverse('menus:login'), {
            'identifier': 'existing@example.com',
            'password': self.password,
        })
        self.assertRedirects(response, reverse('menus:dashboard_overview'))
        self.client.post(reverse('menus:logout'))

        response = self.client.post(reverse('menus:login'), {
            'identifier': 'existing-owner',
            'password': 'wrong-password',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Invalid username/email or password.')

    def test_dashboard_requires_login_and_logout_ends_session(self):
        dashboard_url = reverse('menus:dashboard_overview')
        response = self.client.get(dashboard_url)
        self.assertRedirects(response, f'{reverse("menus:login")}?next={dashboard_url}')

        self.client.force_login(self.user)
        self.assertEqual(self.client.get(dashboard_url).status_code, 200)
        response = self.client.post(reverse('menus:logout'))
        self.assertRedirects(response, reverse('menus:login'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_users_cannot_access_each_others_restaurants(self):
        owner_restaurant = Restaurant.objects.create(
            owner=self.user,
            name='Owner Restaurant',
            slug='owner-restaurant',
        )
        other_user = User.objects.create_user(
            username='other-owner',
            email='other@example.com',
            password=self.password,
        )
        other_restaurant = Restaurant.objects.create(
            owner=other_user,
            name='Other Restaurant',
            slug='other-restaurant',
        )
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse('menus:restaurant_edit', kwargs={'pk': other_restaurant.pk})).status_code,
            404,
        )
        self.assertNotContains(
            self.client.get(reverse('menus:restaurant_list')),
            other_restaurant.name,
        )
        self.assertEqual(
            self.client.get(reverse('menus:restaurant_edit', kwargs={'pk': owner_restaurant.pk})).status_code,
            200,
        )

    def test_public_menu_remains_available_without_login(self):
        restaurant = Restaurant.objects.create(
            owner=self.user,
            name='Public Kitchen',
            slug='public-kitchen',
        )
        response = self.client.get(
            reverse('menus:public_menu', kwargs={'slug': restaurant.slug})
        )
        self.assertEqual(response.status_code, 200)


class OrderManagementSystemTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username='owner_a',
            email='owner_a@example.com',
            password='Password-123',
        )
        self.restaurant_a = Restaurant.objects.create(
            owner=self.user_a,
            name='Lahori Grill',
            slug='lahori-grill',
        )
        self.category_a = MenuCategory.objects.create(
            restaurant=self.restaurant_a,
            name='BBQ',
            display_order=10,
        )
        self.burger_item = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            category=self.category_a,
            name='Crispy Zinger',
            regular_price=Decimal('550.00'),
            availability_status=MenuItem.STATUS_AVAILABLE,
        )
        self.fries_item = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            category=self.category_a,
            name='Loaded Fries',
            regular_price=Decimal('300.00'),
            availability_status=MenuItem.STATUS_AVAILABLE,
        )

        # Restaurant B
        self.user_b = User.objects.create_user(
            username='owner_b',
            email='owner_b@example.com',
            password='Password-123',
        )
        self.restaurant_b = Restaurant.objects.create(
            owner=self.user_b,
            name='Karachi Delight',
            slug='karachi-delight',
        )

    def test_normalize_phone(self):
        self.assertEqual(normalize_phone('0300-1234567'), '923001234567')
        self.assertEqual(normalize_phone('+92 321 9988776'), '923219988776')
        self.assertEqual(normalize_phone('00923331122334'), '923331122334')
        self.assertEqual(normalize_phone('3451234567'), '923451234567')

    def test_snapshot_integrity_on_price_change_and_deletion(self):
        """
        Editing MenuItem price or deleting MenuItem must never alter historical
        OrderItem item_name, unit_price, line_total, or Order.total_amount.
        """
        order = create_order(
            restaurant=self.restaurant_a,
            customer_name='Ali Raza',
            customer_phone='0300-1234567',
            items_payload=[
                {'menu_item_id': self.burger_item.id, 'quantity': 2},
                {'menu_item_id': self.fries_item.id, 'quantity': 1},
            ],
            order_type=Order.TYPE_DELIVERY,
        )

        self.assertEqual(order.total_amount, Decimal('1400.00'))
        self.assertEqual(order.items.count(), 2)

        self.burger_item.regular_price = Decimal('999.00')
        self.burger_item.save()
        self.fries_item.delete()

        order.refresh_from_db()
        items = list(order.items.order_by('id'))
        self.assertEqual(items[0].item_name, 'Crispy Zinger')
        self.assertEqual(items[0].unit_price, Decimal('550.00'))
        self.assertEqual(items[0].line_total, Decimal('1100.00'))
        self.assertEqual(items[1].item_name, 'Loaded Fries')
        self.assertEqual(items[1].unit_price, Decimal('300.00'))
        self.assertEqual(items[1].line_total, Decimal('300.00'))
        self.assertIsNone(items[1].menu_item)
        self.assertEqual(order.total_amount, Decimal('1400.00'))

    def test_create_order_rejects_unavailable_items_invalid_ids_and_quantities(self):
        self.burger_item.availability_status = MenuItem.STATUS_OUT_OF_STOCK
        self.burger_item.save(update_fields=['availability_status'])

        invalid_payloads = [
            [{'menu_item_id': self.burger_item.pk, 'quantity': 1}],
            [{'menu_item_id': 999999, 'quantity': 1}],
            [{'menu_item_id': self.fries_item.pk, 'quantity': 0}],
            [{'menu_item_id': self.fries_item.pk, 'quantity': 100}],
        ]
        for items_payload in invalid_payloads:
            with self.subTest(items_payload=items_payload):
                with self.assertRaises(ValueError):
                    create_order(
                        restaurant=self.restaurant_a,
                        customer_name='Guest',
                        customer_phone='03001234567',
                        items_payload=items_payload,
                    )

        self.assertFalse(Order.objects.filter(restaurant=self.restaurant_a).exists())

    def test_idempotent_external_message_deduplication(self):
        """
        Duplicate external_message_id (e.g. from WhatsApp Cloud API webhook retry)
        returns the existing order without creating duplicate rows or double billing.
        """
        msg_id = 'wamid.HBgLMzkyM...=='
        order_1 = create_order(
            restaurant=self.restaurant_a,
            customer_name='Sara Khan',
            customer_phone='0321-9988776',
            items_payload=[{'menu_item_id': self.burger_item.id, 'quantity': 1}],
            external_message_id=msg_id,
        )
        order_2 = create_order(
            restaurant=self.restaurant_a,
            customer_name='Sara Khan',
            customer_phone='0321-9988776',
            items_payload=[{'menu_item_id': self.burger_item.id, 'quantity': 5}],
            external_message_id=msg_id,
        )
        self.assertEqual(order_1.id, order_2.id)
        self.assertEqual(order_2.items.first().quantity, 1)
        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 1)

    def test_multi_tenant_isolation(self):
        """
        Restaurant A cannot view or update Restaurant B's orders.
        """
        order_b = create_order(
            restaurant=self.restaurant_b,
            customer_name='Customer B',
            customer_phone='0333-1122334',
            items_payload=[{'name': 'Biryani', 'price': '450.00', 'quantity': 1}],
        )

        # User A logs in
        self.client.force_login(self.user_a)

        # User A views order list -> Order B must not appear
        resp = self.client.get(reverse('menus:order_list'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, order_b.order_code)
        self.assertNotContains(resp, 'Customer B')

        # User A tries to transition Order B status -> returns 404
        post_resp = self.client.post(
            reverse('menus:order_status_update', kwargs={'order_id': order_b.id}),
            {'status': Order.STATUS_CONFIRMED},
        )
        self.assertEqual(post_resp.status_code, 404)
        order_b.refresh_from_db()
        self.assertEqual(order_b.status, Order.STATUS_PENDING)

    def test_poll_returns_new_pending_order_details_for_active_restaurant(self):
        order = create_order(
            restaurant=self.restaurant_a,
            customer_name='Sara Khan',
            customer_phone='0321-9988776',
            items_payload=[{'menu_item_id': self.burger_item.id, 'quantity': 2}],
            order_type=Order.TYPE_DINE_IN,
        )
        create_order(
            restaurant=self.restaurant_b,
            customer_name='Other Customer',
            customer_phone='0333-1122334',
            items_payload=[{'name': 'Biryani', 'price': '450.00', 'quantity': 1}],
        )
        self.client.force_login(self.user_a)

        response = self.client.get(reverse('menus:order_poll'), {'since_id': 0})

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['pending_count'], 1)
        self.assertEqual(data['latest_pending_order']['id'], order.id)
        self.assertEqual(data['new_order'], {
            'id': order.id,
            'order_code': order.order_code,
            'customer_name': 'Sara Khan',
            'order_type': 'Dine-in',
            'total_amount': '1100.00',
        })

        overview = self.client.get(reverse('menus:dashboard_overview'))
        self.assertContains(overview, 'order-notification-banner')
        self.assertContains(overview, 'dashboard-order-notification-slot')

    def test_live_order_controls_render_only_on_overview(self):
        self.client.force_login(self.user_a)

        overview = self.client.get(reverse('menus:dashboard_overview'))
        self.assertContains(overview, 'overview-order-controls')
        self.assertContains(overview, 'order-notification-banner')
        self.assertContains(overview, 'mobile-order-notification-controls-slot')

        for url_name in (
            'category_list',
            'item_list',
            'order_list',
            'restaurant_profile',
            'dashboard_theme_settings',
            'whatsapp_setup',
        ):
            response = self.client.get(reverse(f'menus:{url_name}'))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'overview-order-controls')
            self.assertNotContains(response, 'order-notification-banner')
            self.assertNotContains(response, 'mobile-order-notification-controls-slot')
            self.assertContains(response, 'sidebar-pending-badge')

    def test_dashboard_filters_status_update_and_simulation(self):
        """
        Tests order status transitions, simulated orders endpoint, and search filters.
        """
        self.client.force_login(self.user_a)

        # 1. Simulate WhatsApp order
        sim_resp = self.client.post(reverse('menus:order_simulate'))
        self.assertRedirects(sim_resp, reverse('menus:order_list'))
        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 1)
        order = Order.objects.filter(restaurant=self.restaurant_a).first()
        self.assertEqual(order.source, Order.SOURCE_WHATSAPP_BOT)
        self.assertEqual(order.status, Order.STATUS_PENDING)

        # 2. Update status to Confirmed
        status_resp = self.client.post(
            reverse('menus:order_status_update', kwargs={'order_id': order.id}),
            {'status': Order.STATUS_CONFIRMED},
        )
        self.assertRedirects(status_resp, reverse('menus:order_list'))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS_CONFIRMED)
        self.assertIsNotNone(order.confirmed_at)

        # 3. Test filtering by status
        list_resp = self.client.get(reverse('menus:order_list'), {'status': 'confirmed'})
        self.assertContains(list_resp, order.order_code)
        pending_resp = self.client.get(reverse('menus:order_list'), {'status': 'pending'})
        self.assertNotContains(pending_resp, order.order_code)

        # 4. Test search filter
        search_resp = self.client.get(reverse('menus:order_list'), {'q': order.order_code})
        self.assertContains(search_resp, order.order_code)

        # 5. Test polling endpoint
        poll_resp = self.client.get(reverse('menus:order_poll'))
        self.assertEqual(poll_resp.status_code, 200)
        data = poll_resp.json()
        self.assertEqual(data['pending_count'], 0)
        self.assertEqual(data['today_count'], 1)

    def test_order_list_pending_counts_and_pkt_date_boundaries_match_table(self):
        from datetime import datetime, time as dt_time, timedelta
        from django.utils import timezone

        pkt_tz = timezone.get_current_timezone()
        today_pkt = timezone.localdate()
        # 00:30 AM PKT (which is 19:30 UTC of the previous UTC day)
        today_early_pkt = timezone.make_aware(
            datetime.combine(today_pkt, dt_time(0, 30)),
            pkt_tz,
        )
        # 23:30 PM PKT yesterday
        yesterday_late_pkt = timezone.make_aware(
            datetime.combine(today_pkt - timedelta(days=1), dt_time(23, 30)),
            pkt_tz,
        )

        today_pending = create_order(
            restaurant=self.restaurant_a,
            customer_name='Today Pending',
            customer_phone='03001112233',
            items_payload=[{'menu_item_id': self.burger_item.id, 'quantity': 1}],
        )
        yesterday_pending = create_order(
            restaurant=self.restaurant_a,
            customer_name='Yesterday Pending',
            customer_phone='03001112234',
            items_payload=[{'menu_item_id': self.burger_item.id, 'quantity': 1}],
        )
        today_confirmed = create_order(
            restaurant=self.restaurant_a,
            customer_name='Today Confirmed',
            customer_phone='03001112235',
            items_payload=[{'menu_item_id': self.fries_item.id, 'quantity': 1}],
        )
        update_order_status(today_confirmed, Order.STATUS_CONFIRMED)

        # Multi-tenant isolation: Restaurant B order must never appear
        other_pending = create_order(
            restaurant=self.restaurant_b,
            customer_name='Tenant B Pending',
            customer_phone='03331122334',
            items_payload=[{'name': 'Biryani', 'price': '450.00', 'quantity': 1}],
        )

        Order.objects.filter(pk=today_pending.pk).update(created_at=today_early_pkt)
        Order.objects.filter(pk=today_confirmed.pk).update(created_at=today_early_pkt)
        Order.objects.filter(pk=yesterday_pending.pk).update(created_at=yesterday_late_pkt)
        Order.objects.filter(pk=other_pending.pk).update(created_at=today_early_pkt)

        self.client.force_login(self.user_a)

        # Filtering by status=pending & date_range=today must match PKT day & counts
        resp_today = self.client.get(
            reverse('menus:order_list'),
            {'status': 'PENDING', 'date_range': 'TODAY'},
        )
        self.assertEqual(resp_today.status_code, 200)
        self.assertEqual(resp_today.context['current_status'], 'pending')
        self.assertEqual(resp_today.context['date_range'], 'today')
        self.assertEqual(resp_today.context['pending_orders_count'], 1)
        self.assertEqual(resp_today.context['status_counts']['pending'], 1)
        self.assertEqual(resp_today.context['status_counts']['confirmed'], 1)
        self.assertEqual(resp_today.context['status_counts']['all'], 2)
        self.assertEqual(resp_today.context['older_pending_orders_count'], 1)
        self.assertEqual(resp_today.context['all_pending_orders_count'], 2)
        self.assertEqual(len(resp_today.context['orders']), 1)
        self.assertContains(resp_today, today_pending.order_code)
        self.assertNotContains(resp_today, yesterday_pending.order_code)
        self.assertNotContains(resp_today, today_confirmed.order_code)
        self.assertNotContains(resp_today, other_pending.order_code)

        # Switching to date_range=all includes both restaurant A pending orders
        resp_all = self.client.get(
            reverse('menus:order_list'),
            {'status': 'pending', 'date_range': 'all'},
        )
        self.assertEqual(resp_all.status_code, 200)
        self.assertEqual(resp_all.context['pending_orders_count'], 2)
        self.assertEqual(resp_all.context['status_counts']['pending'], 2)
        self.assertEqual(len(resp_all.context['orders']), 2)
        self.assertContains(resp_all, today_pending.order_code)
        self.assertContains(resp_all, yesterday_pending.order_code)
        self.assertNotContains(resp_all, other_pending.order_code)


class WhatsAppIntegrationTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username='wa_owner_a',
            email='wa_a@example.com',
            password='Password-123',
        )
        self.restaurant_a = Restaurant.objects.create(
            owner=self.user_a,
            name='Lahori Grill',
            slug='wa-lahori-grill',
        )
        self.category_a = MenuCategory.objects.create(
            restaurant=self.restaurant_a,
            name='Burgers',
            display_order=10,
            is_active=True,
        )
        self.burger_a = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            category=self.category_a,
            name='Crispy Zinger',
            regular_price=Decimal('550.00'),
            availability_status=MenuItem.STATUS_AVAILABLE,
        )
        self.config_a = WhatsAppConfig.objects.create(
            restaurant=self.restaurant_a,
            is_enabled=True,
            phone_number_id='100111222333',
            waba_id='900111222333',
            access_token='EAAG_SECRET_TOKEN_A',
            verify_token='verify_token_a',
            api_version='v25.0',
        )

        # Restaurant B for multi-tenant isolation tests
        self.user_b = User.objects.create_user(
            username='wa_owner_b',
            email='wa_b@example.com',
            password='Password-123',
        )
        self.restaurant_b = Restaurant.objects.create(
            owner=self.user_b,
            name='Karachi Spice',
            slug='wa-karachi-spice',
        )
        self.category_b = MenuCategory.objects.create(
            restaurant=self.restaurant_b,
            name='Biryani',
            display_order=10,
            is_active=True,
        )
        self.biryani_b = MenuItem.objects.create(
            restaurant=self.restaurant_b,
            category=self.category_b,
            name='Sindhi Biryani',
            regular_price=Decimal('450.00'),
            availability_status=MenuItem.STATUS_AVAILABLE,
        )
        self.config_b = WhatsAppConfig.objects.create(
            restaurant=self.restaurant_b,
            is_enabled=True,
            phone_number_id='200444555666',
            access_token='EAAG_SECRET_TOKEN_B',
            verify_token='verify_token_b',
        )
        self.webhook_url = reverse('menus:whatsapp_webhook')

    def _build_webhook_payload(self, phone_number_id, sender_phone, sender_name, msg_id, msg_obj):
        return {
            'object': 'whatsapp_business_account',
            'entry': [{
                'id': '900111222333',
                'changes': [{
                    'field': 'messages',
                    'value': {
                        'messaging_product': 'whatsapp',
                        'metadata': {
                            'display_phone_number': '15550001111',
                            'phone_number_id': phone_number_id,
                        },
                        'contacts': [{
                            'profile': {'name': sender_name},
                            'wa_id': sender_phone,
                        }],
                        'messages': [
                            {'from': sender_phone, 'id': msg_id, **msg_obj}
                        ],
                    },
                }],
            }],
        }

    def test_webhook_get_verification(self):
        # Valid token returns hub.challenge with 200
        resp = self.client.get(self.webhook_url, {
            'hub.mode': 'subscribe',
            'hub.verify_token': 'verify_token_a',
            'hub.challenge': 'challenge_12345',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content.decode(), 'challenge_12345')

        # A deployment token can verify the shared webhook without a tenant config.
        with patch.dict('os.environ', {'WHATSAPP_VERIFY_TOKEN': 'deployment_token'}):
            resp_env = self.client.get(self.webhook_url, {
                'hub.mode': 'subscribe',
                'hub.verify_token': 'deployment_token',
                'hub.challenge': 'challenge_env',
            })
        self.assertEqual(resp_env.status_code, 200)
        self.assertEqual(resp_env.content.decode(), 'challenge_env')

        # The former public default must not be accepted.
        resp_default = self.client.get(self.webhook_url, {
            'hub.mode': 'subscribe',
            'hub.verify_token': 'menuflow_verify_2026',
            'hub.challenge': 'challenge_default',
        })
        self.assertEqual(resp_default.status_code, 403)

        # Invalid token returns 403 Forbidden
        resp_bad = self.client.get(self.webhook_url, {
            'hub.mode': 'subscribe',
            'hub.verify_token': 'wrong_token',
            'hub.challenge': 'challenge_999',
        })
        self.assertEqual(resp_bad.status_code, 403)

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_end_to_end_bot_ordering_flow_and_idempotency(self, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {'messages': [{'id': 'wamid.out'}]}, 'error': ''}
        sender = '923001234567'
        phone_id = self.config_a.phone_number_id

        # 1. Customer says "Hi" -> receives interactive Categories List
        p1 = self._build_webhook_payload(phone_id, sender, 'Hamza Ali', 'wamid.1', {
            'type': 'text',
            'text': {'body': 'Hi'},
        })
        r1 = self.client.post(self.webhook_url, data=json.dumps(p1), content_type='application/json')
        self.assertEqual(r1.status_code, 200)
        session = WhatsAppSession.objects.get(restaurant=self.restaurant_a, customer_phone=sender)
        self.assertEqual(session.state, WhatsAppSession.STATE_SELECTING_CATEGORY)
        sent_payload_1 = mock_post.call_args[0][1]
        self.assertEqual(sent_payload_1['interactive']['type'], 'list')
        self.assertTrue(
            sent_payload_1['interactive']['body']['text'].startswith(
                '*Lahori Grill* — Welcome!'
            )
        )
        self.assertEqual(sent_payload_1['interactive']['action']['sections'][0]['rows'][0]['id'], f'cat_{self.category_a.id}')

        # 2. Customer picks category -> receives interactive Dishes List
        p2 = self._build_webhook_payload(phone_id, sender, 'Hamza Ali', 'wamid.2', {
            'type': 'interactive',
            'interactive': {'type': 'list_reply', 'list_reply': {'id': f'cat_{self.category_a.id}', 'title': 'Burgers'}},
        })
        self.client.post(self.webhook_url, data=json.dumps(p2), content_type='application/json')
        session.refresh_from_db()
        self.assertEqual(session.state, WhatsAppSession.STATE_SELECTING_ITEM)
        sent_payload_2 = mock_post.call_args[0][1]
        self.assertEqual(sent_payload_2['interactive']['action']['sections'][0]['rows'][0]['id'], f'item_{self.burger_a.id}')

        # 3. Customer picks Crispy Zinger -> added to cart & receives 3 action buttons
        p3 = self._build_webhook_payload(phone_id, sender, 'Hamza Ali', 'wamid.3', {
            'type': 'interactive',
            'interactive': {'type': 'list_reply', 'list_reply': {'id': f'item_{self.burger_a.id}', 'title': 'Crispy Zinger'}},
        })
        self.client.post(self.webhook_url, data=json.dumps(p3), content_type='application/json')
        session.refresh_from_db()
        self.assertEqual(session.state, WhatsAppSession.STATE_CART_REVIEW)
        self.assertEqual(len(session.cart_json), 1)

        # Duplicate wamid.3 webhook retry must NOT increment qty again!
        self.client.post(self.webhook_url, data=json.dumps(p3), content_type='application/json')
        session.refresh_from_db()
        self.assertEqual(session.cart_json[0]['qty'], 1)

        # 4. Customer clicks Checkout / Order -> receives Delivery / Takeaway / Dine-in buttons
        p4 = self._build_webhook_payload(phone_id, sender, 'Hamza Ali', 'wamid.4', {
            'type': 'interactive',
            'interactive': {'type': 'button_reply', 'button_reply': {'id': 'act_checkout', 'title': 'Checkout / Order'}},
        })
        self.client.post(self.webhook_url, data=json.dumps(p4), content_type='application/json')
        session.refresh_from_db()
        self.assertEqual(session.state, WhatsAppSession.STATE_SELECTING_ORDER_TYPE)

        # 5. Customer selects Delivery -> prompted for Delivery Address
        p5 = self._build_webhook_payload(phone_id, sender, 'Hamza Ali', 'wamid.5', {
            'type': 'interactive',
            'interactive': {'type': 'button_reply', 'button_reply': {'id': 'type_delivery', 'title': 'Delivery'}},
        })
        self.client.post(self.webhook_url, data=json.dumps(p5), content_type='application/json')
        session.refresh_from_db()
        self.assertEqual(session.state, WhatsAppSession.STATE_AWAITING_ADDRESS)

        # 6. Customer types address -> real Order + OrderItem snapshot created & cart cleared
        p6 = self._build_webhook_payload(phone_id, sender, 'Hamza Ali', 'wamid.6', {
            'type': 'text',
            'text': {'body': 'House 12, Block B, DHA Phase 5'},
        })
        self.client.post(self.webhook_url, data=json.dumps(p6), content_type='application/json')
        session.refresh_from_db()
        self.assertEqual(session.state, WhatsAppSession.STATE_IDLE)
        self.assertEqual(session.cart_json, [])

        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 1)
        order = Order.objects.get(restaurant=self.restaurant_a)
        self.assertEqual(order.customer_name, 'Hamza Ali')
        self.assertEqual(order.customer_phone, sender)
        self.assertEqual(order.order_type, Order.TYPE_DELIVERY)
        self.assertEqual(order.customer_address, 'House 12, Block B, DHA Phase 5')
        self.assertEqual(order.total_amount, Decimal('550.00'))
        self.assertEqual(order.items.count(), 1)
        self.assertEqual(order.items.first().item_name, 'Crispy Zinger')
        self.assertTrue(
            mock_post.call_args[0][1]['text']['body'].startswith(
                '*Lahori Grill* — ✅ *Order Received!*'
            )
        )
        self.assertIn(
            '*Restaurant:* Lahori Grill',
            mock_post.call_args[0][1]['text']['body'],
        )
        self.assertEqual(
            ProcessedWebhookMessage.objects.filter(message_id='wamid.3').count(),
            1,
        )

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_multi_tenant_phone_number_id_routing(self, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        payload = self._build_webhook_payload(
            self.config_b.phone_number_id,
            '923215551122',
            'Tariq',
            'wamid.tenant_b_1',
            {'type': 'text', 'text': {'body': 'Menu'}},
        )
        self.client.post(self.webhook_url, data=json.dumps(payload), content_type='application/json')

        self.assertTrue(WhatsAppSession.objects.filter(restaurant=self.restaurant_b, customer_phone='923215551122').exists())
        self.assertFalse(WhatsAppSession.objects.filter(restaurant=self.restaurant_a, customer_phone='923215551122').exists())
        sent_payload = mock_post.call_args[0][1]
        self.assertEqual(sent_payload['interactive']['action']['sections'][0]['rows'][0]['id'], f'cat_{self.category_b.id}')

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_restaurant_slug_greeting_binds_session_to_selected_restaurant(self, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        self.config_b.phone_number_id = self.config_a.phone_number_id
        self.config_b.save(update_fields=['phone_number_id'])
        sender = '923215551122'
        payload = self._build_webhook_payload(
            self.config_a.phone_number_id,
            sender,
            'Tariq',
            'wamid.select_restaurant',
            {'type': 'text', 'text': {'body': f'Hi {self.restaurant_b.slug}'}},
        )

        response = self.client.post(
            self.webhook_url,
            data=json.dumps(payload),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        session = WhatsAppSession.objects.get(
            restaurant=self.restaurant_b,
            customer_phone=sender,
        )
        self.assertEqual(session.state, WhatsAppSession.STATE_SELECTING_CATEGORY)
        self.assertFalse(
            WhatsAppSession.objects.filter(
                restaurant=self.restaurant_a,
                customer_phone=sender,
            ).exists()
        )
        self.assertEqual(mock_post.call_args[0][0], self.config_b)
        self.assertTrue(
            mock_post.call_args[0][1]['interactive']['body']['text'].startswith(
                '*Karachi Spice* — Welcome!'
            )
        )

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_dedicated_number_cannot_route_to_other_restaurants_by_slug(self, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        payload = self._build_webhook_payload(
            self.config_a.phone_number_id,
            '923215551122',
            'Tariq',
            'wamid.dedicated_scope',
            {'type': 'text', 'text': {'body': f'Hi {self.restaurant_b.slug}'}},
        )

        response = self.client.post(
            self.webhook_url,
            data=json.dumps(payload),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            WhatsAppSession.objects.filter(
                restaurant=self.restaurant_b,
                customer_phone='923215551122',
            ).exists()
        )
        self.assertIn(self.restaurant_a.slug, mock_post.call_args[0][1]['text']['body'])

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_webhook_supports_meta_user_ids_and_shared_phone_number(self, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        self.config_b.phone_number_id = self.config_a.phone_number_id
        self.config_b.save(update_fields=['phone_number_id'])
        payload = self._build_webhook_payload(
            self.config_a.phone_number_id,
            'placeholder',
            'BSUID Customer',
            'wamid.bsuid_1',
            {'type': 'text', 'text': {'body': f'Hi {self.restaurant_b.slug}'}},
        )
        value = payload['entry'][0]['changes'][0]['value']
        value['messages'][0].pop('from')
        value['messages'][0]['from_user_id'] = 'bsuid_user_77'
        value['contacts'] = [{
            'profile': {'name': 'BSUID Customer'},
            'user_id': 'bsuid_user_77',
        }]

        response = self.client.post(
            self.webhook_url,
            data=json.dumps(payload),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        session = WhatsAppSession.objects.get(
            restaurant=self.restaurant_b,
            customer_phone='user:bsuid_user_77',
        )
        self.assertEqual(session.state, WhatsAppSession.STATE_SELECTING_CATEGORY)
        self.assertEqual(mock_post.call_args[0][1]['to'], 'bsuid_user_77')

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_webhook_verifies_meta_sha256_signature_when_secret_is_configured(self, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        payload = self._build_webhook_payload(
            self.config_a.phone_number_id,
            '923001234567',
            'Signed Customer',
            'wamid.signed_1',
            {'type': 'text', 'text': {'body': 'Menu'}},
        )
        body = json.dumps(payload).encode('utf-8')
        secret = 'unit-test-meta-app-secret'
        signature = 'sha256=' + hmac.new(
            secret.encode('utf-8'),
            body,
            hashlib.sha256,
        ).hexdigest()

        with patch.dict('os.environ', {'WHATSAPP_APP_SECRET': secret}):
            rejected = self.client.post(
                self.webhook_url,
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256='sha256=invalid',
            )
            accepted = self.client.post(
                self.webhook_url,
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=signature,
            )

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(accepted.status_code, 200)

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_status_update_hook_safely_handles_meta_error(self, mock_post):
        # Simulate Meta Cloud API returning an HTTP 401/expired token error
        mock_post.side_effect = RuntimeError('Token expired')

        order = create_order(
            restaurant=self.restaurant_a,
            customer_name='Zainab',
            customer_phone='0300-5556677',
            items_payload=[{'menu_item_id': self.burger_a.id, 'quantity': 1}],
            source=Order.SOURCE_WHATSAPP_BOT,
        )

        # Must NOT raise exception; dashboard status transition must succeed
        updated = update_order_status(order, Order.STATUS_CONFIRMED)
        self.assertEqual(updated.status, Order.STATUS_CONFIRMED)
        self.assertTrue(mock_post.called)
        self.assertIn(
            'Lahori Grill',
            mock_post.call_args[0][1]['text']['body'],
        )

    def test_whatsapp_setup_page_preserves_blank_token(self):
        self.client.force_login(self.user_a)
        url = reverse('menus:whatsapp_setup')
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'WhatsApp Cloud API Setup')

        # Save settings with blank access_token -> must preserve existing EAAG_SECRET_TOKEN_A
        post_resp = self.client.post(url, {
            'is_enabled': 'on',
            'phone_number_id': '100111222333',
            'waba_id': '900111222333',
            'access_token': '',
            'verify_token': 'updated_verify_token',
            'api_version': 'v25.0',
            'welcome_message': 'Salam! Welcome to Lahori Grill.',
        })
        self.assertRedirects(post_resp, url)
        self.config_a.refresh_from_db()
        self.assertEqual(self.config_a.access_token, 'EAAG_SECRET_TOKEN_A')
        self.assertEqual(self.config_a.verify_token, 'updated_verify_token')

    def test_ai_parser_normalises_menu_ids_and_strips_hallucinated_items(self):
        menu_items = [
            {'id': self.burger_a.id, 'name': self.burger_a.name, 'price': '550.00'},
        ]
        # Foreign/invalid item ID (self.biryani_b.id belongs to restaurant_b) must be stripped
        result = _normalise_result(
            {
                'intent': 'add_items',
                'items': [
                    {'id': self.burger_a.id, 'qty': 2},
                    {'id': self.biryani_b.id, 'qty': 3},
                    {'id': 999999, 'qty': 1},
                ],
                'delivery_type': 'Dine In',
                'address': 'Table 5',
                'phone': None,
                'reply': 'Added 2 Crispy Zinger.',
            },
            menu_items,
        )
        self.assertEqual(result['intent'], 'add_items')
        self.assertEqual(result['items'], [{'id': self.burger_a.id, 'qty': 2}])
        self.assertEqual(result['delivery_type'], 'dine_in')
        self.assertEqual(result['address'], 'Table 5')

        # If Gemini key is absent, parser cleanly signals deterministic fallback
        with patch.dict('os.environ', {'GEMINI_API_KEY': '', 'GOOGLE_API_KEY': ''}):
            fallback_res = parse_whatsapp_message('2 zinger', self.restaurant_a.name, menu_items)
        self.assertEqual(fallback_res, {'intent': 'fallback'})

    @patch('menus.services.whatsapp_service._post_graph_api')
    @patch('menus.services.whatsapp_service.parse_whatsapp_message')
    def test_roman_urdu_checkout_requires_final_confirmation_before_order_creation(self, mock_parse, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {'messages': [{'id': 'wamid.out'}]}, 'error': ''}
        sender = '923009998877'

        # 1. Customer orders in Roman Urdu
        mock_parse.return_value = {
            'intent': 'add_items',
            'items': [{'id': self.burger_a.id, 'qty': 2}],
            'delivery_type': None,
            'address': None,
            'phone': None,
            'reply': '2 Crispy Zinger cart mein add kar diye hain.',
        }
        handle_incoming_message(self.config_a, sender, 'Bilal', 'wamid.ru.1', 'text', '2 crispy zinger bhejo')
        session = WhatsAppSession.objects.get(restaurant=self.restaurant_a, customer_phone=sender)
        self.assertEqual(session.cart_json[0]['qty'], 2)
        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 0)

        # 2. Checkout prompt -> Delivery selection
        mock_parse.return_value = {
            'intent': 'set_delivery_type',
            'items': [],
            'delivery_type': 'delivery',
            'address': None,
            'phone': None,
            'reply': 'Delivery ke liye address bhej dein.',
        }
        handle_incoming_message(self.config_a, sender, 'Bilal', 'wamid.ru.2', 'text', 'delivery chahiye')
        session.refresh_from_db()
        self.assertEqual(session.state, WhatsAppSession.STATE_AWAITING_ADDRESS)
        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 0)

        # 3. Address + phone provided -> moves to AWAITING_CONFIRMATION (NO order created yet!)
        mock_parse.return_value = {
            'intent': 'set_address',
            'items': [],
            'delivery_type': 'delivery',
            'address': 'House 7, Gulberg II, Lahore',
            'phone': '03001234567',
            'reply': 'Address save ho gaya.',
        }
        handle_incoming_message(self.config_a, sender, 'Bilal', 'wamid.ru.3', 'text', 'House 7, Gulberg II, Lahore 03001234567')
        session.refresh_from_db()
        self.assertEqual(session.state, WhatsAppSession.STATE_AWAITING_CONFIRMATION)
        self.assertEqual(session.delivery_address, 'House 7, Gulberg II, Lahore')
        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 0)

        # 4. Customer sends Roman Urdu final confirmation -> Django creates DB Order!
        mock_parse.return_value = {
            'intent': 'confirm_order',
            'items': [],
            'delivery_type': None,
            'address': None,
            'phone': None,
            'reply': 'Confirm kar raha hoon.',
        }
        handle_incoming_message(self.config_a, sender, 'Bilal', 'wamid.ru.4', 'text', 'haan order kar do')
        session.refresh_from_db()
        self.assertEqual(session.state, WhatsAppSession.STATE_IDLE)
        self.assertEqual(session.cart_json, [])
        order = Order.objects.get(restaurant=self.restaurant_a, customer_phone=sender)
        self.assertEqual(order.total_amount, Decimal('1100.00'))
        self.assertEqual(order.customer_address, 'House 7, Gulberg II, Lahore')
        self.assertIn('03001234567', order.notes)

    @patch('menus.services.whatsapp_service._post_graph_api')
    @patch('menus.services.whatsapp_service.parse_whatsapp_message')
    def test_multiple_items_removal_and_ambiguous_replies_keep_consistent_cart(self, mock_parse, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        fries = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            category=self.category_a,
            name='Loaded Fries',
            regular_price=Decimal('300.00'),
            availability_status=MenuItem.STATUS_AVAILABLE,
        )
        sender = '923004445566'

        # Add multiple items at once
        mock_parse.return_value = {
            'intent': 'add_items',
            'items': [
                {'id': self.burger_a.id, 'qty': 2},
                {'id': fries.id, 'qty': 1},
            ],
            'delivery_type': None,
            'address': None,
            'phone': None,
            'reply': '',
        }
        handle_incoming_message(self.config_a, sender, 'Sara', 'wamid.m.1', 'text', '2 crispy zinger and 1 loaded fries')
        session = WhatsAppSession.objects.get(restaurant=self.restaurant_a, customer_phone=sender)
        self.assertEqual(len(session.cart_json), 2)

        # Ambiguous reply should ask clarification without corrupting cart
        mock_parse.return_value = {
            'intent': 'unclear',
            'items': [],
            'delivery_type': None,
            'address': None,
            'phone': None,
            'reply': 'Which item would you like to remove: Crispy Zinger or Loaded Fries?',
        }
        handle_incoming_message(self.config_a, sender, 'Sara', 'wamid.m.2', 'text', 'remove it')
        session.refresh_from_db()
        self.assertEqual(len(session.cart_json), 2)
        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 0)

        # Remove Crispy Zinger completely; Loaded Fries remains with accurate DB price
        mock_parse.return_value = {
            'intent': 'remove_items',
            'items': [{'id': self.burger_a.id, 'qty': 99}],
            'delivery_type': None,
            'address': None,
            'phone': None,
            'reply': '',
        }
        handle_incoming_message(self.config_a, sender, 'Sara', 'wamid.m.3', 'text', 'remove crispy zinger')
        session.refresh_from_db()
        self.assertEqual(len(session.cart_json), 1)
        self.assertEqual(session.cart_json[0]['id'], fries.id)
        self.assertIn('300.00', mock_post.call_args[0][1]['interactive']['body']['text'])

    @patch('menus.services.whatsapp_service._post_graph_api')
    @patch('menus.services.whatsapp_service.parse_whatsapp_message')
    def test_empty_cart_checkout_and_takeaway_selection_validation(self, mock_parse, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        sender = '923117778899'

        # Checkout on empty cart must NOT create any order
        mock_parse.return_value = {
            'intent': 'confirm_order',
            'items': [],
            'delivery_type': None,
            'address': None,
            'phone': None,
            'reply': '',
        }
        handle_incoming_message(self.config_a, sender, 'Usman', 'wamid.e.1', 'text', 'checkout')
        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 0)
        self.assertIn('empty', mock_post.call_args[0][1]['text']['body'].lower())

        # Add item + select Takeaway -> asks confirmation -> confirm creates Takeaway order cleanly
        mock_parse.return_value = {
            'intent': 'add_items',
            'items': [{'id': self.burger_a.id, 'qty': 1}],
            'delivery_type': None,
            'address': None,
            'phone': None,
            'reply': '',
        }
        handle_incoming_message(self.config_a, sender, 'Usman', 'wamid.e.2', 'text', '1 crispy zinger')

        mock_parse.return_value = {
            'intent': 'set_delivery_type',
            'items': [],
            'delivery_type': 'takeaway',
            'address': None,
            'phone': None,
            'reply': '',
        }
        handle_incoming_message(self.config_a, sender, 'Usman', 'wamid.e.3', 'text', 'takeaway')
        session = WhatsAppSession.objects.get(restaurant=self.restaurant_a, customer_phone=sender)
        self.assertEqual(session.state, WhatsAppSession.STATE_AWAITING_CONFIRMATION)
        self.assertEqual(Order.objects.filter(restaurant=self.restaurant_a).count(), 0)

        mock_parse.return_value = {
            'intent': 'confirm_order',
            'items': [],
            'delivery_type': None,
            'address': None,
            'phone': None,
            'reply': '',
        }
        handle_incoming_message(self.config_a, sender, 'Usman', 'wamid.e.4', 'text', 'confirm')
        order = Order.objects.get(restaurant=self.restaurant_a, customer_phone=sender)
        self.assertEqual(order.order_type, Order.TYPE_TAKEAWAY)
        self.assertEqual(order.total_amount, Decimal('550.00'))

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_multi_restaurant_session_isolation_and_duplicate_message_guard(self, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        sender = '923001112233'

        # Customer interacts with Restaurant A and Restaurant B separately
        handle_incoming_message(
            self.config_a, sender, 'Ali', 'wamid.iso.a1', 'interactive', f'item_{self.burger_a.id}'
        )
        handle_incoming_message(
            self.config_b, sender, 'Ali', 'wamid.iso.b1', 'interactive', f'item_{self.biryani_b.id}'
        )
        # Re-sending identical wamid.iso.a1 must be ignored by session guard
        handle_incoming_message(
            self.config_a, sender, 'Ali', 'wamid.iso.a1', 'interactive', f'item_{self.burger_a.id}'
        )
        # Attempting to add Restaurant B's dish to Restaurant A session must be rejected
        handle_incoming_message(
            self.config_a, sender, 'Ali', 'wamid.iso.a2', 'interactive', f'item_{self.biryani_b.id}'
        )

        sess_a = WhatsAppSession.objects.get(restaurant=self.restaurant_a, customer_phone=sender)
        sess_b = WhatsAppSession.objects.get(restaurant=self.restaurant_b, customer_phone=sender)
        self.assertEqual(len(sess_a.cart_json), 1)
        self.assertEqual(sess_a.cart_json[0]['id'], self.burger_a.id)
        self.assertEqual(sess_a.cart_json[0]['qty'], 1)
        self.assertEqual(len(sess_b.cart_json), 1)
        self.assertEqual(sess_b.cart_json[0]['id'], self.biryani_b.id)

    @patch('menus.services.whatsapp_service._post_graph_api')
    def test_expired_24_hour_window_blocks_freeform_and_falls_back_to_template(self, mock_post):
        mock_post.return_value = {'ok': True, 'status_code': 200, 'data': {}, 'error': ''}
        sender = '923008887766'
        session = WhatsAppSession.objects.create(
            restaurant=self.restaurant_a,
            customer_phone=sender,
            customer_name='Tariq',
            last_incoming_message_at=timezone.now() - timedelta(hours=25),
        )
        self.assertFalse(is_customer_window_open(session))

        order = create_order(
            restaurant=self.restaurant_a,
            customer_name='Tariq',
            customer_phone=sender,
            items_payload=[{'menu_item_id': self.burger_a.id, 'quantity': 1}],
            source=Order.SOURCE_WHATSAPP_BOT,
        )

        # Without approved template configured, expired window blocks freeform text
        blocked_res = send_order_status_notification(self.config_a, order)
        self.assertFalse(blocked_res['ok'])
        self.assertTrue(blocked_res.get('window_closed'))
        self.assertFalse(mock_post.called)

        # With approved template configured, status notification sends template message instead
        self.config_a.fallback_template_name = 'order_status_update'
        self.config_a.save(update_fields=['fallback_template_name'])
        tpl_res = send_order_status_notification(self.config_a, order)
        self.assertTrue(tpl_res['ok'])
        self.assertEqual(mock_post.call_args[0][1]['type'], 'template')
        self.assertEqual(mock_post.call_args[0][1]['template']['name'], 'order_status_update')

    def test_token_refresh_never_overwrites_valid_token_on_error(self):
        self.config_a.token_expires_at = timezone.now() + timedelta(days=5)
        self.config_a.save(update_fields=['token_expires_at'])
        with patch.dict('os.environ', {'META_APP_ID': 'app123', 'META_APP_SECRET': 'secret456'}):
            with patch('menus.services.whatsapp_service.urllib.request.urlopen', side_effect=RuntimeError('Network down')):
                res = refresh_whatsapp_access_token(self.config_a)
        self.assertFalse(res['ok'])
        self.config_a.refresh_from_db()
        self.assertEqual(self.config_a.access_token, 'EAAG_SECRET_TOKEN_A')
        self.assertIn('Network down', self.config_a.last_token_error)



