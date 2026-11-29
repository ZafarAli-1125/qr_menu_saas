# MenuFlow

MenuFlow is a multi-restaurant digital menu platform built with Django. Restaurant owners manage their menus from a themed dashboard, then share a public menu and downloadable QR code with customers.

## Features

- Account signup, login, and restaurant ownership boundaries.
- Multiple restaurant workspaces per owner, with profiles, contact details, logos, and cover images.
- Categories, menu items, pricing and discounts, availability, and dietary/popularity badges.
- Independent dashboard and public-menu themes with live previews.
- Public menu pages and downloadable QR codes.
- Order management and optional WhatsApp ordering/webhook integration.
- Responsive dashboard and public pages styled with the Glassy Prism CSS assets.

## Architecture

- **Application:** Django 5.2, with project configuration in `qr_menu_saas/` and product logic in `menus/`.
- **Templates and assets:** Django templates in `templates/`; project CSS and JavaScript in `static/`.
- **Runtime:** Gunicorn serves the WSGI application. WhiteNoise serves compressed, manifest-versioned static files collected into `staticfiles/`.
- **Database:** SQLite works for local development. Set `DATABASE_URL` to a managed PostgreSQL URL for production.
- **Uploads:** Restaurant and menu images are stored under `media/`. The supplied Compose configuration uses a persistent named volume; production deployments need a durable mounted volume or object storage for uploads.

## Local development

### Docker Compose

Copy the example environment file and start the application:

```powershell
Copy-Item .env.example .env
docker compose up --build
```

Or, in a Unix-like shell:

```sh
cp .env.example .env
docker compose up --build
```

Open [http://localhost:8000](http://localhost:8000). The container collects static assets and applies database migrations on startup. Compose stores SQLite in a named persistent volume and uploads under `./media/`. On first startup, an existing project-root `db.sqlite3` is copied into the volume before migrations run.

Stop the containers with `docker compose down`; the database volume and host media remain in place.

### Run Django directly

Create a virtual environment, install dependencies, and configure local settings:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:DJANGO_DEBUG = "True"
```

The settings use the project-root `db.sqlite3` by default. To use another database URL, set `DATABASE_URL` in the shell before running Django. The project does not automatically load `.env` in a direct Python run; export any values you need in the shell or use a local environment loader. With `DJANGO_DEBUG=True`, a development-only secret key fallback is provided.

```powershell
python manage.py migrate
python manage.py runserver
```

Set `DJANGO_DEBUG=True` for local development; production must use `False` and a strong secret key.

## Production deployment

1. Build and publish the Docker image from this repository. The image starts with `docker-entrypoint.sh`, which runs `collectstatic --noinput`, retries migrations while the database becomes available, and starts two Gunicorn workers on `0.0.0.0:${PORT:-8000}`.
2. Provision a managed PostgreSQL database and set `DATABASE_URL` to the provider's connection URL. Do not use SQLite for a multi-instance deployment.
3. Configure the deployment's environment variables:
   - `DJANGO_SECRET_KEY`: a unique, high-entropy secret; keep it out of source control.
   - `DJANGO_DEBUG=False`.
   - `ALLOWED_HOSTS`: comma-separated hostnames, including the cloud provider hostname and `menuflow.zafaralil.me` when it is attached.
   - `CSRF_TRUSTED_ORIGINS`: comma-separated full origins, including `https://menuflow.zafaralil.me`.
   - `DATABASE_URL`: the managed PostgreSQL URL.
   - `PORT`: the port supplied by the host (commonly `8000`).
   - `DJANGO_SECURE_SSL_REDIRECT=True` and `DJANGO_SECURE_HSTS_SECONDS=31536000` when HTTPS is terminated by the host's reverse proxy. `SECURE_PROXY_SSL_HEADER` is configured for the forwarded HTTPS scheme.
   - `WHATSAPP_VERIFY_TOKEN`: an optional random shared verification token. Per-restaurant tokens configured in the dashboard are also supported.
   - `WHATSAPP_APP_SECRET`: optional Meta App Secret; when set, the webhook rejects requests without a valid `X-Hub-Signature-256` header.
4. Configure the custom domain with the cloud host, point its DNS records to the target it provides, and enable its TLS certificate. Add the domain to both `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS`.
5. Attach durable storage for `media/` or configure an object-storage service. Use provider backups for PostgreSQL and uploaded files; container filesystems may be ephemeral.
6. Configure the host's readiness/uptime probe to request `/healthz/`. It returns HTTP 200 with `{"status": "ok"}` without authentication or `ALLOWED_HOSTS` host validation; other routes retain normal host validation.

The application deliberately fails to start in production mode if `DJANGO_SECRET_KEY` is missing. `python manage.py check --deploy` reports Django's deployment security checks; run it with the same production environment variables used by the deployment.

## Checks and tests

```sh
python manage.py check
python manage.py check --deploy
python manage.py test
```

The test command runs the Django test suite against a temporary test database.

## Docker operations

```sh
docker compose up -d --build
docker compose exec web python manage.py migrate --noinput
docker compose exec web python manage.py seed_demo
curl --fail http://127.0.0.1:8000/healthz/
```

`seed_demo` can be run repeatedly; it creates sample restaurants, categories, menu items, and a sample order without duplicating them.
Avoid `docker compose down --volumes` unless you intend to delete the persistent SQLite volume.
