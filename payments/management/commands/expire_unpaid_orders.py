from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from audit.services import log_action
from orders import stock
from orders.models import Order


class Command(BaseCommand):
    help = 'Expire orders still awaiting payment past their window, and return their reserved stock.'

    def handle(self, *args, **options):
        now = timezone.now()
        expired = 0
        for order_id in Order.objects.filter(status=Order.PENDING_PAYMENT, expires_at__lt=now).values_list('pk', flat=True):
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order_id)
                if order.status != Order.PENDING_PAYMENT or order.expires_at >= now:
                    continue
                stock.release_order_stock(order)
                order.status = Order.EXPIRED
                order.save(update_fields=['status'])
                for seller_order in order.seller_orders.all():
                    seller_order.status = seller_order.CANCELLED
                    seller_order.cancelled_at = now
                    seller_order.cancelled_by = 'SYSTEM'
                    seller_order.cancel_reason = 'Payment window expired'
                    seller_order.save(update_fields=['status', 'cancelled_at', 'cancelled_by', 'cancel_reason'])
                log_action(actor=None, action='ORDER_EXPIRED', target=order)
                expired += 1
        self.stdout.write(self.style.SUCCESS(f'Expired {expired} order(s).'))
