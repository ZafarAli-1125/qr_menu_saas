from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name='DashboardThemeSelection',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('workspace_key', models.CharField(default='default', max_length=50, unique=True)),
                ('theme', models.CharField(
                    choices=[
                        ('professional_light', 'Professional Light'),
                        ('premium_dark', 'Premium Dark'),
                        ('modern_neutral', 'Modern Neutral'),
                    ],
                    default='professional_light',
                    max_length=40,
                )),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': 'Dashboard Theme Selection',
                'verbose_name_plural': 'Dashboard Theme Selections',
            },
        ),
        migrations.CreateModel(
            name='Restaurant',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=150)),
                ('slug', models.SlugField(max_length=170, unique=True)),
                ('logo', models.ImageField(blank=True, null=True, upload_to='restaurants/logos/')),
                ('cover_banner', models.ImageField(blank=True, null=True, upload_to='restaurants/banners/')),
                ('description', models.TextField(blank=True)),
                ('contact_number', models.CharField(blank=True, max_length=40)),
                ('address', models.CharField(blank=True, max_length=255)),
                ('opening_hours', models.CharField(blank=True, help_text='e.g. Mon–Sun: 11:00 AM – 11:30 PM', max_length=150)),
                ('instagram_url', models.URLField(blank=True)),
                ('facebook_url', models.URLField(blank=True)),
                ('twitter_url', models.URLField(blank=True)),
                ('website_url', models.URLField(blank=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'ordering': ['name'],
            },
        ),
        migrations.CreateModel(
            name='PublicMenuThemeSelection',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('theme', models.CharField(
                    choices=[
                        ('modern_minimal', 'Modern Minimal'),
                        ('premium_restaurant', 'Premium Restaurant'),
                        ('modern_delivery', 'Modern Food Delivery'),
                    ],
                    default='modern_minimal',
                    max_length=40,
                )),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('restaurant', models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='public_theme_config',
                    to='menus.restaurant',
                )),
            ],
            options={
                'verbose_name': 'Public Menu Theme Selection',
                'verbose_name_plural': 'Public Menu Theme Selections',
            },
        ),
        migrations.CreateModel(
            name='MenuCategory',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=100)),
                ('display_order', models.PositiveIntegerField(default=0)),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('restaurant', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='categories',
                    to='menus.restaurant',
                )),
            ],
            options={
                'verbose_name_plural': 'Menu Categories',
                'ordering': ['display_order', 'name'],
                'unique_together': {('restaurant', 'name')},
            },
        ),
        migrations.CreateModel(
            name='MenuItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('image', models.ImageField(blank=True, null=True, upload_to='menu_items/')),
                ('name', models.CharField(max_length=150)),
                ('description', models.TextField(blank=True)),
                ('regular_price', models.DecimalField(decimal_places=2, max_digits=10)),
                ('discount_price', models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ('is_veg', models.BooleanField(default=False, verbose_name='Veg Badge')),
                ('is_spicy', models.BooleanField(default=False, verbose_name='Spicy Badge')),
                ('is_popular', models.BooleanField(default=False, verbose_name='Popular Badge')),
                ('availability_status', models.CharField(
                    choices=[('available', 'Available'), ('out_of_stock', 'Out of Stock')],
                    default='available',
                    max_length=20,
                )),
                ('display_order', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('category', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='items',
                    to='menus.menucategory',
                )),
                ('restaurant', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='items',
                    to='menus.restaurant',
                )),
            ],
            options={
                'ordering': ['category__display_order', 'display_order', 'name'],
            },
        ),
    ]
