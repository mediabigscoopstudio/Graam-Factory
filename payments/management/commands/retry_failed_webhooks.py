from django.core.management.base import BaseCommand

from payments.webhooks import retry_failed


class Command(BaseCommand):
    help = 'Re-run every webhook event stored as FAILED.'

    def handle(self, *args, **options):
        succeeded = retry_failed()
        self.stdout.write(self.style.SUCCESS(f'{succeeded} failed event(s) now processed.'))
