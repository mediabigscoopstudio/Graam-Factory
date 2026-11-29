from django.core.management.base import BaseCommand

from orders.models import Order
from payments.gateway import RazorpayGateway
from payments.services import ensure_transfer_ids


class Command(BaseCommand):
    help = 'Fetch Razorpay transfer ids for paid orders whose transfers do not have one yet.'

    def handle(self, *args, **options):
        gateway = RazorpayGateway()
        done = 0
        for order in Order.objects.filter(status=Order.PAID, seller_orders__transfer__razorpay_transfer_id__isnull=True).distinct():
            try:
                if ensure_transfer_ids(order, gateway=gateway):
                    done += 1
            except Exception as error:
                self.stderr.write(f'Order {order.number}: {error}')
        self.stdout.write(self.style.SUCCESS(f'Attached transfer ids for {done} order(s).'))
