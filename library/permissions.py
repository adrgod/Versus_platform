"""Who may change the shared catalogue.

Ordinary accounts are listeners: they play, browse, rate and review. Changing the
shared catalogue (source folder, imports, lookups, tag writes, photos, documents)
needs the ``library.manage_catalogue`` permission, normally given through the
"Library Editors" group. Active superusers always have it.
"""

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied


MANAGE_CATALOGUE = "library.manage_catalogue"
EDITORS_GROUP = "Library Editors"


def can_manage_catalogue(user):
        return bool(user and user.is_authenticated and user.is_active and user.has_perm(MANAGE_CATALOGUE))


def editor_required(view):
        """Send anonymous visitors to the login page; refuse signed-in listeners with 403."""

        @wraps(view)
        def wrapped(request, *args, **kwargs):
                if not request.user.is_authenticated:
                        return redirect_to_login(request.get_full_path())
                if not can_manage_catalogue(request.user):
                        raise PermissionDenied
                return view(request, *args, **kwargs)

        return wrapped


def ensure_editors_group(**kwargs):
        """Create the permission and the editors group if missing; safe to run repeatedly.

        Runs on post_migrate. The permission is made here with get_or_create rather than
        waiting for auth's own post_migrate handler, so the result does not depend on
        signal order. Existing users are never added to the group.
        """
        from django.contrib.auth.models import Group, Permission
        from django.contrib.contenttypes.models import ContentType

        from .models import LibraryState

        content_type = ContentType.objects.get_for_model(LibraryState)
        permission, _ = Permission.objects.get_or_create(
                content_type=content_type,
                codename="manage_catalogue",
                defaults={"name": "Can manage the shared music catalogue"},
        )
        group, _ = Group.objects.get_or_create(name=EDITORS_GROUP)
        group.permissions.add(permission)
