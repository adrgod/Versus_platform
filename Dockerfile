FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_DEBUG=false \
    DJANGO_DB_PATH=/app/db/db.sqlite3

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

RUN groupadd --gid 10001 versus \
    && useradd --uid 10001 --gid versus --no-create-home versus \
    && mkdir -p /app/db /app/staticfiles /music \
    && chown versus:versus /app/db /app/staticfiles

COPY manage.py ./
COPY versus_site/ ./versus_site/
COPY library/ ./library/
COPY templates/ ./templates/
COPY static/ ./static/
COPY config.docker.json ./config.json
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

USER versus
EXPOSE 8000

ENTRYPOINT ["sh", "/usr/local/bin/docker-entrypoint.sh"]
# Job state and locks are process-local: keep exactly one worker.
CMD ["gunicorn", "versus_site.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "16", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-"]
