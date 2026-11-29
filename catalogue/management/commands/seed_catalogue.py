from django.core.management.base import BaseCommand

from catalogue.seed import seed_catalogue


class Command(BaseCommand):
    help = 'Create or update starter document types, categories and requirements. Safe to re-run.'

    def handle(self, *args, **options):
        counts = seed_catalogue()
        for model_name in ('DocumentType', 'Category', 'CategoryDocumentRequirement'):
            row = {k: counts.get((model_name, k), 0) for k in ('created', 'updated', 'unchanged')}
            self.stdout.write(
                f"{model_name}: created {row['created']}, updated {row['updated']}, unchanged {row['unchanged']}"
            )
