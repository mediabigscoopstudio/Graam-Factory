import datetime

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from orders.fulfilment import CANCELLABLE, cancel_seller_order
from orders.models import SellerOrder

STUCK_AFTER = datetime.timedelta(minutes=15)


def stuck_cancels(now=None):
    """Seller orders whose cancellation was claimed more than 15 minutes ago and never finished."""
    now = now or timezone.now()
    # A claim with no timestamp predates the column, so it is treated as stuck.
    old = Q(cancel_started_at__lt=now - STUCK_AFTER) | Q(cancel_started_at__isnull=True)
    return SellerOrder.objects.filter(old, cancel_in_progress=True, status__in=CANCELLABLE).select_related('order', 'seller')


class Command(BaseCommand):
    help = 'Resume cancellations that were claimed more than 15 minutes ago and did not finish (refund or finalise).'

    def handle(self, *args, **options):
        resumed = 0
        for seller_order in stuck_cancels():
            try:
                cancel_seller_order(seller_order, actor=None, system=True, gateway=self._gateway(),
                                    reason=seller_order.cancel_reason or 'Cancellation resumed by the scheduled job')
                resumed += 1
            except Exception as error:
                self.stderr.write(f'Seller order {seller_order.pk} still stuck: {error}')
        self.stdout.write(self.style.SUCCESS(f'Resumed {resumed} cancellation(s).'))

    def _gateway(self):
        from payments.gateway import RazorpayGateway
        return RazorpayGateway()
