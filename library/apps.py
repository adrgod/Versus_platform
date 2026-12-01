from django.apps import AppConfig
from django.db.models.signals import post_migrate


class LibraryConfig(AppConfig):
    name = 'library'

    def ready(self):
        from .permissions import ensure_editors_group

        post_migrate.connect(ensure_editors_group, sender=self, dispatch_uid="library.ensure_editors_group")
