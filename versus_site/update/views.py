"""
Superuser-only "Update application" page, mounted inside the Django admin.

GET lists releases or shows a confirmation for one; it has no side effects
beyond reading GitHub and the host state mount. POST requires CSRF, an
unexpired selection token bound to the user/operation/release, and the
current password every time (counted by django-axes like any login).
"""

import os
from functools import wraps

from django.contrib import admin
from django.contrib.auth import authenticate
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from deployment import protocol

from . import config as update_config
from . import dispatch as update_dispatch
from . import github
from . import readiness

TOKEN_SALT = 'versus_site.update.selection'
TOKEN_MAX_AGE_SECONDS = 15 * 60
SESSION_KEY = 'versus_update_dispatched'
TEMPLATE = 'admin/versus_update.html'


def superuser_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if not (user.is_authenticated and user.is_active and user.is_superuser):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


def make_token(user, operation_id, release, commit):
    return signing.dumps(
        {'u': user.pk, 'o': operation_id, 'r': release.id, 't': release.tag, 'c': commit},
        salt=TOKEN_SALT,
    )


def read_token(user, token):
    """Return the validated selection or ``None`` if forged, expired or someone else's."""
    if not isinstance(token, str) or len(token) > 1024:
        return None
    try:
        data = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE_SECONDS)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict) or set(data) != {'u', 'o', 'r', 't', 'c'} or data['u'] != user.pk:
        return None
    try:
        protocol.validate_request(
            {'operation_id': data['o'], 'release_id': data['r'], 'tag': data['t'], 'commit': data['c']}
        )
    except protocol.ProtocolError:
        return None
    return data


def shared_state(config):
    """
    ``(active_status, problem)`` from the host-owned state mount. The host lock
    is authoritative; this only stops obviously concurrent requests early.
    """
    if not config.state_dir:
        return None, ''
    try:
        status = protocol.read_status(config.state_dir)
    except protocol.ProtocolError:
        return None, 'The update status file is unreadable; check the NAS before starting another update.'
    if os.path.lexists(os.path.join(config.state_dir, protocol.MAINTENANCE_FILE)):
        return status, 'The application is in maintenance mode; an update may still be running.'
    if status and status['phase'] not in protocol.TERMINAL_PHASES:
        return status, 'An update is already in progress.'
    return status, ''


def _context(request, config, **extra):
    status, state_problem = shared_state(config) if config.ready else (None, '')
    context = dict(
        admin.site.each_context(request),
        title='Update application',
        config=config,
        current_commit=update_config.current_commit(),
        status=status,
        status_link=protocol.status_url(status['operation_id']) if status else '',
        state_problem=state_problem,
        repository=protocol.REPOSITORY,
    )
    context.update(extra)
    return context


def _token(config):
    return update_config.read_github_token(config)


@sensitive_variables('token')
def _get(request, config):
    if not config.ready:
        return render(request, TEMPLATE, _context(request, config))
    raw = request.GET.get('release')
    try:
        token = _token(config)
    except (OSError, ValueError):
        return render(request, TEMPLATE, _context(request, config, error='The GitHub token file could not be read.'))
    if raw is None:
        try:
            releases = github.list_releases(token)
        except github.ReleaseSourceError as exc:
            return render(request, TEMPLATE, _context(request, config, error=exc.message))
        return render(request, TEMPLATE, _context(request, config, releases=releases, listed=True))
    if not raw.isascii() or not raw.isdigit() or len(raw) > 16 or not protocol.is_release_id(int(raw)):
        return render(request, TEMPLATE, _context(request, config, error='Invalid release.'), status=400)
    try:
        release, commit = github.resolve_release(int(raw), token)
    except github.ReleaseSourceError as exc:
        return render(request, TEMPLATE, _context(request, config, error=exc.message))
    operation_id = protocol.new_operation_id()
    return render(
        request,
        TEMPLATE,
        _context(
            request,
            config,
            selected=release,
            commit=commit,
            selection_token=make_token(request.user, operation_id, release, commit),
            is_current=commit == update_config.current_commit(),
        ),
    )


@sensitive_variables('password')
def _post(request, config):
    def fail(message, status):
        return render(request, TEMPLATE, _context(request, config, error=message), status=status)

    if not config.ready:
        return fail('Updates are not configured.', 409)
    selection = read_token(request.user, request.POST.get('selection', ''))
    if selection is None:
        return fail('This selection has expired or is invalid. Choose the release again.', 400)

    password = request.POST.get('password', '')
    user = None
    if password:
        user = authenticate(request=request, username=request.user.get_username(), password=password)
    if user is None or user.pk != request.user.pk or not user.is_superuser:
        # Failed attempts are counted by django-axes; a lockout becomes its 429.
        return fail('Password confirmation failed.', 403)

    operation_id = selection['o']
    dispatched = request.session.get(SESSION_KEY, {})
    if operation_id in dispatched:
        # Browser retry of the same selection: never send it twice.
        return HttpResponseRedirect(protocol.status_url(operation_id))
    if selection['c'] == update_config.current_commit():
        return fail('That release is already running; nothing to do.', 409)
    _, state_problem = shared_state(config)
    if state_problem:
        return fail(state_problem, 409)

    result = update_dispatch.dispatch(config, operation_id, selection['r'], selection['t'], selection['c'])
    if result.outcome in (update_dispatch.ACCEPTED, update_dispatch.UNKNOWN):
        dispatched = {k: v for k, v in dispatched.items() if protocol.is_operation_id(k)}
        dispatched[operation_id] = result.outcome
        request.session[SESSION_KEY] = dict(list(dispatched.items())[-20:])
    if result.outcome == update_dispatch.ACCEPTED:
        return HttpResponseRedirect(protocol.status_url(operation_id))
    if result.outcome == update_dispatch.UNKNOWN:
        return render(
            request,
            TEMPLATE,
            _context(request, config, unknown_operation=operation_id, unknown_link=protocol.status_url(operation_id)),
            status=202,
        )
    if result.outcome == update_dispatch.REJECTED:
        return fail(f'The NAS refused the update ({result.error_code}).', 409)
    return fail('The update could not be sent to the NAS.', 502)


@sensitive_post_parameters('password')
@require_http_methods(['GET', 'POST'])
@superuser_required
def update_application(request):
    config = update_config.load_config()
    if request.method == 'POST':
        return _post(request, config)
    return _get(request, config)


# admin_view adds the admin login redirect, CSRF protection and never_cache.
update_application_view = admin.site.admin_view(update_application)


@require_http_methods(['GET', 'HEAD'])
def update_ready_view(request):
    """
    Public, unauthenticated probe used by the status page to decide when to
    leave maintenance. Bypasses the admission gate (it only reads) and reveals
    nothing beyond ready / not ready; the commit is never returned.
    """
    operation_id = request.GET.get('operation', '')
    if set(request.GET) - {'operation'} or not protocol.is_operation_id(operation_id):
        response = JsonResponse({'ready': False}, status=400)
    else:
        try:
            readiness.check_public(operation_id)
            response = JsonResponse({'ready': True, 'operation_id': operation_id})
        except Exception:
            response = JsonResponse({'ready': False}, status=503)
    response['Cache-Control'] = 'no-store'
    return response
