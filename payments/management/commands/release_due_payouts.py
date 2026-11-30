from django.core.management.base import BaseCommand
from django.utils import timezone

from orders.models import ReturnRequest, SellerOrder

from payments.models import Refund, RefundLine, Transfer
from payments.services import release_transfer


class Command(BaseCommand):
    help = 'Release held transfers whose seller order was delivered and whose hold has passed, with no open return.'

    def handle(self, *args, **options):
        now = timezone.now()
        # Open means requested, being checked, or approved but not yet refunded. A refund still in flight with
        # lines on this seller's order also holds the payout. Another seller's refund does not.
        open_returns = ReturnRequest.objects.filter(status__in=ReturnRequest.OPEN_STATUSES).values('seller_order_id')
        refunding = RefundLine.objects.filter(
            refund__status__in=[Refund.PENDING_APPROVAL, Refund.PROCESSING]
        ).values('order_item__seller_order_id')
        due = (Transfer.objects.filter(status=Transfer.ON_HOLD, seller_order__status=SellerOrder.DELIVERED,
                                       release_after__lte=now)
               .exclude(seller_order_id__in=open_returns)
               .exclude(seller_order_id__in=refunding)
               .select_related('seller_order'))
        released = 0
        for transfer in due:
            try:
                release_transfer(transfer, gateway=self._gateway(), actor=None, reason='Scheduled release')
                released += 1
            except Exception as error:
                self.stderr.write(f'Transfer {transfer.pk} not released: {error}')
        self.stdout.write(self.style.SUCCESS(f'Released {released} transfer(s).'))

    def _gateway(self):
        from payments.gateway import RazorpayGateway
        return RazorpayGateway()
