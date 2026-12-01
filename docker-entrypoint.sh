#!/bin/sh
set -eu

if [ -z "${DJANGO_SECRET_KEY:-}" ]; then
    printf '%s\n' 'Set DJANGO_SECRET_KEY to a long random value before starting the container.' >&2
    exit 1
fi

if [ "$#" -eq 0 ]; then
    printf '%s\n' 'No command supplied; use the default Docker CMD or pass a command.' >&2
    exit 1
fi

if [ "$1" = "gunicorn" ]; then
    python manage.py migrate --noinput
    python manage.py collectstatic --noinput
fi

exec "$@"
