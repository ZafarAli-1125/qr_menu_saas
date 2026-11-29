#!/bin/sh
set -eu

case "${DATABASE_URL:-}" in
    sqlite://*)
        if [ ! -f /data/db.sqlite3 ] && [ -f /legacy/db.sqlite3 ]; then
            cp /legacy/db.sqlite3 /data/db.sqlite3
            echo "Copied the existing project SQLite database into persistent container storage."
        fi
        ;;
esac

python manage.py collectstatic --noinput

migration_attempt=1
until python manage.py migrate --noinput; do
    if [ "$migration_attempt" -ge 30 ]; then
        echo "Database migrations failed after 30 attempts; check DATABASE_URL and database availability." >&2
        exit 1
    fi
    echo "Database is not ready for migrations (attempt ${migration_attempt}/30); retrying in 2 seconds." >&2
    migration_attempt=$((migration_attempt + 1))
    sleep 2
done

exec gunicorn qr_menu_saas.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers 2
