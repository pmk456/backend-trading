"""
Django settings for the TradeSim Pro backend.

The whole exchange lives in memory (see exchange/engine.py), so this project needs
no database: restarting the server opens a fresh simulated market.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env_list(name, default=''):
    """Read a comma-separated environment variable as a list."""
    return [item.strip() for item in os.getenv(name, default).split(',') if item.strip()]


# Locally these defaults just work. On Render they come from environment variables
# (see render.yaml): a generated secret key, DEBUG off, and the site's own host name.
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'django-insecure-tradesim-local-development-only')
DEBUG = os.getenv('DJANGO_DEBUG', '1') == '1'

ALLOWED_HOSTS = ['127.0.0.1', 'localhost', *env_list('DJANGO_ALLOWED_HOSTS')]
if os.getenv('RENDER_EXTERNAL_HOSTNAME'):          # set automatically by Render
    ALLOWED_HOSTS.append(os.environ['RENDER_EXTERNAL_HOSTNAME'])

INSTALLED_APPS = [
    'corsheaders',
    'exchange',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',        # must come before CommonMiddleware
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.common.CommonMiddleware',
]

# CORS: which websites may call this API from the browser. In production that is the
# Netlify site, e.g. CORS_ALLOWED_ORIGINS=https://tradesim-pro.netlify.app
CORS_ALLOWED_ORIGINS = env_list('CORS_ALLOWED_ORIGINS', 'http://localhost:5173,http://127.0.0.1:5173')

# Render terminates HTTPS in front of the app and forwards the request over HTTP.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

ROOT_URLCONF = 'config.urls'
WSGI_APPLICATION = 'config.wsgi.application'

# No database: accounts, orders and prices are kept in memory by the exchange engine.
DATABASES = {}

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = False
USE_TZ = False

# ---------------------------------------------------------------------------
# Simulated exchange settings (can be overridden with environment variables)
# ---------------------------------------------------------------------------

# Simulated seconds that pass per real second. 10 means one trading day (6.5 hours)
# takes about 39 real minutes. Change it live from the Control Room page.
MARKET_SPEED = int(os.getenv('MARKET_SPEED', '10'))

# Set a number to get the same price history every time the server starts.
MARKET_SEED = os.getenv('MARKET_SEED') or None

# Move prices automatically in a background thread (tests switch this off).
MARKET_AUTOTICK = os.getenv('MARKET_AUTOTICK', '1') == '1'
