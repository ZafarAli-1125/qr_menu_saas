from django.db import migrations, models


def clear_shared_verify_tokens(apps, schema_editor):
    WhatsAppConfig = apps.get_model('menus', 'WhatsAppConfig')
    WhatsAppConfig.objects.filter(verify_token='menuflow_verify_2026').update(verify_token='')


class Migration(migrations.Migration):

    dependencies = [
        ('menus', '0006_dashboardthemeselection_color_type_and_more'),
    ]

    operations = [
        migrations.RunPython(clear_shared_verify_tokens, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='whatsappconfig',
            name='verify_token',
            field=models.CharField(blank=True, default='', max_length=120),
        ),
    ]
