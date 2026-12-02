FROM python:3.14-slim

# Commit this image was built from; the NAS update helper passes the pinned
# release commit. Empty for manual builds (the update page then reports unknown).
ARG APP_COMMIT=''

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_DEBUG=false \
    DJANGO_DB_PATH=/app/db/db.sqlite3 \
    APP_COMMIT=${APP_COMMIT}

LABEL org.opencontainers.image.source="https://github.com/adrgod/Versus_platform" \
      org.opencontainers.image.revision="${APP_COMMIT}"

WORKDIR /app

# SSH client only: the app dispatches to the NAS update helper. Client only, no privilege tools.
RUN apt-get update \
    && apt-get install --no-install-recommends -y openssh-client \
    && rm -rf /var/lib/apt/lists/*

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
# Shared request/status protocol only; the host helper and its tests stay out.
COPY deployment/__init__.py deployment/protocol.py ./deployment/
COPY config.docker.json ./config.json
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# COPY preserves restrictive host modes; the non-root runtime must read sources.
RUN chmod -R a+rX /app /usr/local/bin/docker-entrypoint.sh

USER versus
EXPOSE 8000

ENTRYPOINT ["sh", "/usr/local/bin/docker-entrypoint.sh"]
# Job state and locks are process-local: keep exactly one worker.
CMD ["gunicorn", "versus_site.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "16", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-"]
