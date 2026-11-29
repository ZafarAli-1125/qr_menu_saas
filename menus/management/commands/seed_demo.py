import io
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from PIL import Image, ImageDraw

from menus.models import (
    DashboardThemeSelection,
    MenuCategory,
    MenuItem,
    Order,
    PublicMenuThemeSelection,
    Restaurant,
)
from menus.services.order_service import create_order


def _make_placeholder_image(width, height, bg_rgb, accent_rgb, label):
    """Generate a clean PNG placeholder image in memory."""
    img = Image.new('RGB', (width, height), bg_rgb)
    draw = ImageDraw.Draw(img)
    draw.rectangle(
        [16, 16, width - 16, height - 16],
        outline=accent_rgb,
        width=4,
    )
    draw.text((width // 2 - len(label) * 3, height // 2 - 6), label, fill=accent_rgb)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return ContentFile(buf.getvalue())


class Command(BaseCommand):
    help = 'Seed sample restaurants, categories, and menu items for testing.'

    def handle(self, *args, **options):
        owner = get_user_model().objects.filter(is_active=True).first()
        DashboardThemeSelection.objects.get_or_create(
            workspace_key='default',
            defaults={
                'theme': DashboardThemeSelection.THEME_AURORA_FROST,
                'color_type': DashboardThemeSelection.COLOR_GLACIER_INDIGO,
            },
        )

        demo_restaurants = [
            {
                'name': 'Ember & Oak Bistro',
                'slug': 'ember-and-oak-bistro',
                'description': 'Wood-fired burgers, artisan pizzas, and smoky BBQ plates crafted fresh daily.',
                'contact_number': '+1 (555) 234-8890',
                'address': '412 Market Street, Suite 100',
                'opening_hours': 'Mon–Sun: 11:00 AM – 11:00 PM',
                'instagram_url': 'https://instagram.com/emberandoak',
                'website_url': 'https://emberandoak.example.com',
                'public_theme': PublicMenuThemeSelection.THEME_DARK_BISTRO,
                'colors': ((31, 27, 24), (200, 169, 126)),
                'categories': [
                    ('Burgers', [
                        ('Smoked Brisket Burger', 'Double-aged cheddar, caramelized onions, house smoky glaze on brioche.', '15.50', '12.99', False, False, True, 'available'),
                        ('Crispy Portobello Melt', 'Herb-roasted portobello mushroom, provolone, garlic aioli.', '13.00', None, True, False, False, 'available'),
                    ]),
                    ('Pizza', [
                        ('Truffle Wild Mushroom', 'Wood-fired sourdough crust, mozzarella, roasted cremini, thyme.', '18.00', None, True, False, True, 'available'),
                        ('Spicy Diavola', 'Calabrian chili oil, pepperoni, crushed San Marzano tomatoes.', '19.00', '16.50', False, True, True, 'available'),
                    ]),
                    ('BBQ', [
                        ('Hickory Baby Back Ribs', 'Half-rack slow-smoked ribs with bourbon molasses glaze.', '24.00', None, False, False, True, 'available'),
                        ('Charred Peri-Peri Wings', 'Six flame-grilled wings tossed in fiery citrus chili rub.', '12.50', None, False, True, False, 'out_of_stock'),
                    ]),
                    ('Drinks', [
                        ('Sparkling Yuzu Lemonade', 'Fresh-pressed lemon, yuzu zest, mint, sparkling mineral water.', '5.50', None, True, False, False, 'available'),
                    ]),
                    ('Desserts', [
                        ('Warm Espresso Brownie', 'Dark chocolate fudge brownie with sea salt caramel drizzle.', '8.50', '7.00', True, False, True, 'available'),
                    ]),
                ],
            },
            {
                'name': 'Urban Bite Express',
                'slug': 'urban-bite-express',
                'description': 'Fast, bold street-style burgers, wok noodles, and combo deals.',
                'contact_number': '+1 (555) 890-4411',
                'address': '88 Central Avenue',
                'opening_hours': 'Daily: 12:00 PM – 1:00 AM',
                'instagram_url': 'https://instagram.com/urbanbiteexpress',
                'public_theme': PublicMenuThemeSelection.THEME_STREET_FLYER,
                'colors': ((5, 150, 105), (255, 255, 255)),
                'categories': [
                    ('Fast Food', [
                        ('Nashville Hot Crunch', 'Buttermilk fried chicken thigh, spicy slaw, pickles.', '11.50', '9.50', False, True, True, 'available'),
                        ('Loaded Street Fries', 'Crispy skin-on fries, cheese sauce, jalapenos, scallions.', '6.50', None, True, True, False, 'available'),
                    ]),
                    ('Chinese', [
                        ('Szechuan Chilli Noodles', 'Hand-pulled noodles wok-tossed with chili oil and crisp greens.', '12.00', None, True, True, True, 'available'),
                    ]),
                    ('Deals', [
                        ('Duo Smash Combo', 'Two classic smash burgers, two regular fries, and two sodas.', '26.00', '21.99', False, False, True, 'available'),
                    ]),
                ],
            },
        ]

        for r_data in demo_restaurants:
            restaurant, created = Restaurant.objects.get_or_create(
                slug=r_data['slug'],
                defaults={
                    'name': r_data['name'],
                    'description': r_data['description'],
                    'contact_number': r_data['contact_number'],
                    'address': r_data['address'],
                    'opening_hours': r_data['opening_hours'],
                    'instagram_url': r_data.get('instagram_url', ''),
                    'website_url': r_data.get('website_url', ''),
                },
            )
            if owner and restaurant.owner_id is None:
                restaurant.owner = owner
            bg, fg = r_data['colors']
            if not restaurant.logo:
                restaurant.logo.save(
                    f'{restaurant.slug}-logo.png',
                    _make_placeholder_image(300, 300, bg, fg, restaurant.name[:12]),
                    save=False,
                )
            if not restaurant.cover_banner:
                restaurant.cover_banner.save(
                    f'{restaurant.slug}-banner.png',
                    _make_placeholder_image(1200, 480, bg, fg, restaurant.name),
                    save=False,
                )
            restaurant.save()

            PublicMenuThemeSelection.objects.update_or_create(
                restaurant=restaurant,
                defaults={'theme': r_data['public_theme']},
            )

            for order_idx, (cat_name, items) in enumerate(r_data['categories'], start=1):
                cat, _ = MenuCategory.objects.get_or_create(
                    restaurant=restaurant,
                    name=cat_name,
                    defaults={'display_order': order_idx * 10, 'is_active': True},
                )
                for item_idx, (name, desc, reg, disc, veg, spicy, pop, status) in enumerate(items, start=1):
                    item, item_created = MenuItem.objects.get_or_create(
                        restaurant=restaurant,
                        category=cat,
                        name=name,
                        defaults={
                            'description': desc,
                            'regular_price': Decimal(reg),
                            'discount_price': Decimal(disc) if disc else None,
                            'is_veg': veg,
                            'is_spicy': spicy,
                            'is_popular': pop,
                            'availability_status': status,
                            'display_order': item_idx * 10,
                        },
                    )
                    if item_created and not item.image:
                        item.image.save(
                            f'{restaurant.slug}-{cat_name.lower()}-{item_idx}.png',
                            _make_placeholder_image(600, 450, (241, 245, 249), bg, name[:18]),
                            save=True,
                        )

        order_restaurant = Restaurant.objects.get(slug='ember-and-oak-bistro')
        order_items = list(
            MenuItem.objects.filter(
                restaurant=order_restaurant,
                availability_status=MenuItem.STATUS_AVAILABLE,
            ).order_by('id')[:2]
        )
        if order_items:
            create_order(
                restaurant=order_restaurant,
                customer_name='MenuFlow Demo Guest',
                customer_phone='15551230000',
                items_payload=[
                    {'menu_item_id': item.pk, 'quantity': 1}
                    for item in order_items
                ],
                order_type=Order.TYPE_TAKEAWAY,
                notes='Idempotent sample order created by seed_demo.',
                source=Order.SOURCE_WEB_MENU,
                external_message_id='menuflow-demo-order-ember-and-oak-bistro',
            )

        self.stdout.write(self.style.SUCCESS(
            'Demo restaurants, categories, menu items, and sample orders seeded successfully.'
        ))
