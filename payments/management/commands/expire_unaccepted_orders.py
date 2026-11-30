from django.core.management.base import BaseCommand
from django.utils import timezone

from orders.fulfilment import cancel_seller_order
from orders.models import SellerOrder
from payments.gateway import RazorpayGateway


class Command(BaseCommand):
    help = ('Cancel paid seller orders the seller did not accept in time. The customer is refunded in full for '
            'that seller\'s part, the transfer is reversed, and the stock goes back.')

    def handle(self, *args, **options):
        now = timezone.now()
        late = SellerOrder.objects.filter(status=SellerOrder.PAID, accept_by__lt=now)
        if not late.exists():
            self.stdout.write('No unaccepted orders past their deadline.')
            return
        gateway = RazorpayGateway()
        cancelled, failed = 0, 0
        for seller_order in late.select_related('order', 'seller'):
            try:
                cancel_seller_order(seller_order, actor=None, system=True, gateway=gateway,
                                    reason='The seller did not accept the order in time.', now=now)
                cancelled += 1
            except Exception as error:
                failed += 1
                self.stderr.write(f'Seller order {seller_order.pk} not cancelled: {error}')
        self.stdout.write(self.style.SUCCESS(f'Cancelled {cancelled} order(s); {failed} need attention.'))
