"""
Deployment security helpers: environment-driven settings validation, trusted
proxy client-IP handling and the login lockout response used by django-axes.

Settings contract (environment variables):

- DJANGO_DEBUG (default "true"): local development mode.
- DJANGO_SECRET_KEY: required and strong whenever DEBUG is false.
- DJANGO_HTTPS=true: production HTTPS mode. Requires DEBUG=false, a strong
  secret, explicit exact DJANGO_ALLOWED_HOSTS and https:// exact
  DJANGO_CSRF_TRUSTED_ORIGINS (no wildcards). Enables secure cookies and
  HTTPS redirect.
- DJANGO_HSTS_SECONDS (default 0): HSTS max-age, only applied in HTTPS mode.
  includeSubDomains and preload are never sent.
- DJANGO_TRUST_PROXY=true: only for an app reachable solely through one Caddy
  proxy (no published app port). X-Forwarded-Proto marks HTTPS and the single
  X-Forwarded-For value set by Caddy becomes the client IP. Missing or
  malformed values are rejected with 400. Without it, forwarded headers are
  ignored and the socket REMOTE_ADDR is used.

Login throttling policy (django-axes, database handler): a client is locked
out after LOGIN_FAILURE_LIMIT failures from the same IP address, or against the
same username from any address, within LOGIN_COOLOFF. The lockout lasts
LOGIN_COOLOFF from the last counted failure; attempts while locked out do not
extend it. A successful login clears the counters. Username lockout means an
attacker can temporarily block a known username's logins; that is the accepted
trade-off for stopping distributed guessing.
"""

import ipaddress
from datetime import timedelta
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse, HttpResponseBadRequest

LOGIN_FAILURE_LIMIT = 5
LOGIN_COOLOFF = timedelta(minutes=15)

TRUE_VALUES = {'1', 'true', 'yes', 'on'}
FALSE_VALUES = {'0', 'false', 'no', 'off', ''}


def env_bool(environ, name, default=False):
    raw = environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ImproperlyConfigured(f'{name} must be true or false.')


def env_list(environ, name, default=''):
    return [item.strip() for item in environ.get(name, default).split(',') if item.strip()]


def env_hsts_seconds(environ):
    raw = environ.get('DJANGO_HSTS_SECONDS', '0').strip() or '0'
    if not raw.isdigit():
        raise ImproperlyConfigured('DJANGO_HSTS_SECONDS must be a non-negative integer.')
    return int(raw)


def is_weak_secret(secret):
    # Mirrors Django's security.W009 check.
    return (
        not secret
        or secret.startswith('django-insecure-')
        or len(secret) < 50
        or len(set(secret)) < 5
    )


def validate_secret(secret, debug):
    if not debug and is_weak_secret(secret):
        raise ImproperlyConfigured(
            'DJANGO_SECRET_KEY must be set to a long random value (50+ characters) '
            'when DEBUG is false.'
        )


def validate_https(debug, hosts_env_set, allowed_hosts, csrf_origins):
    if debug:
        raise ImproperlyConfigured('DJANGO_HTTPS=true cannot be combined with DJANGO_DEBUG=true.')
    if not hosts_env_set or not allowed_hosts:
        raise ImproperlyConfigured('DJANGO_HTTPS=true requires explicit DJANGO_ALLOWED_HOSTS.')
    for host in allowed_hosts:
        if '*' in host or host.startswith('.') or '/' in host or ':' in host.strip('[]'):
            raise ImproperlyConfigured(
                f'DJANGO_ALLOWED_HOSTS entry {host!r} must be an exact hostname without wildcards.'
            )
    if not csrf_origins:
        raise ImproperlyConfigured('DJANGO_HTTPS=true requires DJANGO_CSRF_TRUSTED_ORIGINS.')
    for origin in csrf_origins:
        parts = urlsplit(origin)
        if (
            parts.scheme != 'https'
            or not parts.hostname
            or '*' in origin
            or parts.path not in ('', '/')
            or parts.query
            or parts.fragment
            or parts.username
        ):
            raise ImproperlyConfigured(
                f'DJANGO_CSRF_TRUSTED_ORIGINS entry {origin!r} must be an exact https:// origin.'
            )


def parse_single_ip(value):
    """Return the normalised IP if value is exactly one IP address, else None."""
    if not value or ',' in value:
        return None
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


class TrustedProxyMiddleware:
    """
    With DJANGO_TRUST_PROXY, replace REMOTE_ADDR with the single client IP that
    Caddy writes to X-Forwarded-For and reject requests where it is missing or
    malformed. Otherwise the forwarded headers are left unused.
    """

    def __init__(self, get_response):
        from django.conf import settings

        self.get_response = get_response
        self.trust_proxy = settings.VERSUS_TRUST_PROXY

    def __call__(self, request):
        if self.trust_proxy:
            client_ip = parse_single_ip(request.META.get('HTTP_X_FORWARDED_FOR', ''))
            if client_ip is None:
                return HttpResponseBadRequest('Bad request.', content_type='text/plain')
            request.META['REMOTE_ADDR'] = client_ip
        return self.get_response(request)


def client_ip(request):
    """AXES_CLIENT_IP_CALLABLE: always the (possibly proxy-validated) REMOTE_ADDR."""
    return request.META.get('REMOTE_ADDR') or None


def lockout_response(request, original_response=None, credentials=None):
    """AXES_LOCKOUT_CALLABLE: generic plain-text 429 that reveals nothing about the account."""
    response = HttpResponse(
        'Too many failed login attempts. Please try again later.\n',
        status=429,
        content_type='text/plain; charset=utf-8',
    )
    response['Retry-After'] = str(int(LOGIN_COOLOFF.total_seconds()))
    return response
