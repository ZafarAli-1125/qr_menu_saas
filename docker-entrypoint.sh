#!/bin/sh
set -eu

# Run collectstatic here only if not already pre-built in Dockerfile
if [ ! -d "/app/staticfiles/admin" ]; then
    python manage.py collectstatic --noinput
fi

migration_attempt=1
until python manage.py migrate --noinput; do
    if [ "$migration_attempt" -ge 15 ]; then
        echo "Database migrations failed after 15 attempts; check DATABASE_URL and Neon availability." >&2
        exit 1
    fi
    echo "Database is not ready for migrations (attempt ${migration_attempt}/15); retrying in 2 seconds." >&2
    migration_attempt=$((migration_attempt + 1))
    sleep 2
done

exec gunicorn qr_menu_saas.wsgi:application \
    --bind "0.0.0.0:${PORT:-8080}" \
    --workers 2 \
    --threads 4 \
    --timeout 120 \
    --access-logfile - \
    --error-logfile -