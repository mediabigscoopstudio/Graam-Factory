from django.core.management.base import BaseCommand

from payments.gateway import RazorpayGateway
from payments.models import Refund
from payments.services import resume_refund


class Command(BaseCommand):
    help = 'Continue every refund stuck in PROCESSING. Each step is looked up before it is retried.'

    def handle(self, *args, **options):
        resumed, failed = 0, 0
        gateway = RazorpayGateway()
        for refund in Refund.objects.filter(status=Refund.PROCESSING).order_by('created_at'):
            try:
                resume_refund(refund, gateway=gateway)
                resumed += 1
            except Exception as error:
                failed += 1
                self.stderr.write(f'Refund {refund.pk} still processing: {error}')
        self.stdout.write(self.style.SUCCESS(f'Resumed {resumed} refund(s); {failed} still need attention.'))
