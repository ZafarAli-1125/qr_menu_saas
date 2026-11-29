"""WSGI config for qr_menu_saas project."""
import os
from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'qr_menu_saas.settings')
application = get_wsgi_application()
