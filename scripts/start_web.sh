#!/bin/sh
set -eu

# Run against the runtime database, never the image-builder's database. Do not
# serve requests if the release schema could not be applied. Replicas serialize
# migrations through a PostgreSQL advisory lock.
python manage.py migrate_release
exec daphne -b 0.0.0.0 -p "${PORT:-8000}" marketlift.asgi:application
