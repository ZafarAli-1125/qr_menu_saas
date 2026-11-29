"""ASGI config for qr_menu_saas project."""
import os
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'qr_menu_saas.settings')
application = get_asgi_application()
