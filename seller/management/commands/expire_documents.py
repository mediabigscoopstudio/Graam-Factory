from django.core.management.base import BaseCommand

from seller.services import expire_documents


class Command(BaseCommand):
    help = 'Expire approved seller documents past their expiry date and pause dependent products.'

    def handle(self, *args, **options):
        count = expire_documents()
        self.stdout.write(self.style.SUCCESS(f'Expired {count} document(s).'))
