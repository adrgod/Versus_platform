"""Test helpers shared by the library test modules."""

from django.contrib.auth.models import Group

from .permissions import EDITORS_GROUP, ensure_editors_group


def make_editor(user):
        """Put ``user`` in the Library Editors group, as an owner would, and return it."""
        ensure_editors_group()
        user.groups.add(Group.objects.get(name=EDITORS_GROUP))
        return user
