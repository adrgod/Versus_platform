import json

from django.core.management.base import BaseCommand, CommandError

from versus_site.update import readiness


class Command(BaseCommand):
    help = (
        "Report to the update host whether this image is ready for an operation. "
        "Prints exactly {\"ready\": true, \"commit\", \"operation_id\"} or fails with a "
        "short reason code. Deliberately not behind the update gate."
    )

    def add_arguments(self, parser):
        parser.add_argument("--commit", required=True)
        parser.add_argument("--operation", required=True)

    def handle(self, *args, **options):
        commit, operation_id = options["commit"], options["operation"]
        try:
            own = readiness.check(operation_id, commit)
        except readiness.NotReady as error:
            raise CommandError(error.code) from None
        except Exception:
            raise CommandError("check_failed") from None
        self.stdout.write(json.dumps({"ready": True, "commit": own, "operation_id": operation_id}))
