from django.core.management.base import BaseCommand

from view_api.views import apply_due_scheduled_stops


class Command(BaseCommand):
    help = (
        "Stop computers whose Force stop timer has finished. "
        "Run every minute from cron so the 5-minute wait works even when nobody is on the dashboard."
    )

    def handle(self, *args, **options):
        result = apply_due_scheduled_stops()
        self.stdout.write(
            "Stopped {stopped}. Skipped {skipped}. Errors {errors}.".format(
                stopped=result["stopped"],
                skipped=result["skipped"],
                errors=len(result["errors"]),
            )
        )
        for item in result["errors"]:
            self.stderr.write(item)
