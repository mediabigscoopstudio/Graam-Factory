"""Seller-order fulfilment: accept, pack, dispatch, deliver, cancel.

Who may act: the owning seller, or a master user as an override. An override needs a written reason and is
marked as an override in the audit row. No one else can change a seller order. A customer may cancel their own
order before dispatch; a rule (system) may cancel an order the seller never accepted.

Cancelling is three steps, so no lock is held during the refund and nothing else can move the order meanwhile:
  1. claim: a short transaction sets cancel_in_progress. Accept, pack, dispatch and deliver refuse the order.
  2. refund the customer for this seller's part through the payments refund services, reversing the transfer.
  3. finalise: under lock, re-check the status, put the units back on the shelf (once, tracked per item), and
     mark the order cancelled.
A crash between steps leaves the claim set. Calling cancel again continues from where it stopped.

orders does not import payments at module level; the refund call is imported when it is needed.
"""
import datetime

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.permissions import is_master_user
from audit.services import log_action

from . import stock
from .models import FeeConfig, Order, SellerOrder, Shipment

CANCELLABLE = (SellerOrder.PAID, SellerOrder.ACCEPTED, SellerOrder.PACKED)


def _role(seller_order, actor, *, override_reason='', allow_customer=False, system=False):
    """Who is acting: SELLER, MASTER (an override), CUSTOMER or SYSTEM."""
    if system:
        if actor is not None:
            raise PermissionDenied('System actions have no user.')
        return 'SYSTEM'
    if actor is None:
        raise PermissionDenied('Sign in to do this.')
    if actor.pk == seller_order.seller.user_id:
        return 'SELLER'
    if allow_customer and actor.pk == seller_order.order.customer_id:
        return 'CUSTOMER'
    if is_master_user(actor):
        if not (override_reason or '').strip():
            raise ValidationError('A written reason is required for a master override.')
        return 'MASTER'
    raise PermissionDenied('Only the seller of this order can do this.')


def _locked(seller_order):
    return (SellerOrder.objects.select_for_update(of=('self',))
            .select_related('order', 'seller').get(pk=seller_order.pk))


def _audit(action, seller_order, *, actor, role, before, note='', request=None, extra=None):
    after = {'status': seller_order.status, 'override': role == 'MASTER'}
    after.update(extra or {})
    log_action(actor=actor, action=action, target=seller_order, before={'status': before}, after=after,
               note=note, request=request)


def _step(seller_order, to_status, *, from_status, actor, override_reason, action, set_fields,
          after=None, request=None):
    """Move a seller order one step. `after(locked)` runs in the same transaction as the status change."""
    role = _role(seller_order, actor, override_reason=override_reason)
    with transaction.atomic():
        locked = _locked(seller_order)
        if locked.cancel_in_progress:
            raise ValidationError('This order is being cancelled, so it cannot move forward.')
        if locked.order.status != Order.PAID:
            raise ValidationError(f'The order is {locked.order.status}, so this seller order cannot move.')
        if locked.status != from_status:
            raise ValidationError(f'This seller order is {locked.status}; it must be {from_status} for this step.')
        before = locked.status
        locked.status = to_status
        for field, value in set_fields(locked).items():
            setattr(locked, field, value)
        locked.save()
        if after is not None:
            after(locked)
        _audit(action, locked, actor=actor, role=role, before=before, note=override_reason, request=request)
        return locked


def accept_order(seller_order, *, actor, override_reason='', now=None, request=None):
    """PAID to ACCEPTED, before the accept deadline."""
    now = now or timezone.now()
    current = SellerOrder.objects.get(pk=seller_order.pk)
    if current.accept_by is not None and now > current.accept_by:
        role = _role(seller_order, actor, override_reason=override_reason)
        if role != 'MASTER':
            raise ValidationError('The time to accept this order has passed.')
    return _step(seller_order, SellerOrder.ACCEPTED, from_status=SellerOrder.PAID, actor=actor,
                 override_reason=override_reason, action='SELLER_ORDER_ACCEPTED',
                 set_fields=lambda so: {'accepted_at': now}, request=request)


def pack_order(seller_order, *, actor, override_reason='', now=None, request=None):
    now = now or timezone.now()
    return _step(seller_order, SellerOrder.PACKED, from_status=SellerOrder.ACCEPTED, actor=actor,
                 override_reason=override_reason, action='SELLER_ORDER_PACKED',
                 set_fields=lambda so: {'packed_at': now}, request=request)


def dispatch_order(seller_order, *, actor, carrier_name, tracking_number, tracking_url='',
                   override_reason='', now=None, request=None):
    """PACKED to DISPATCHED. The shipment is created in the same transaction as the status change."""
    now = now or timezone.now()
    if not (carrier_name or '').strip() or not (tracking_number or '').strip():
        raise ValidationError('Enter the courier name and the tracking number.')

    def create_shipment(locked):
        Shipment.objects.create(
            seller_order=locked, carrier_name=carrier_name.strip(), tracking_number=tracking_number.strip(),
            tracking_url=tracking_url, status=Shipment.IN_TRANSIT, shipped_at=now, entered_by=actor,
        )

    return _step(seller_order, SellerOrder.DISPATCHED, from_status=SellerOrder.PACKED, actor=actor,
                 override_reason=override_reason, action='SELLER_ORDER_DISPATCHED',
                 set_fields=lambda so: {'dispatched_at': now}, after=create_shipment, request=request)


def mark_delivered(seller_order, *, actor, override_reason='', now=None, request=None):
    """DISPATCHED to DELIVERED. Starts the payout hold in the same transaction as the status change."""
    now = now or timezone.now()
    fees = FeeConfig.current(now)
    release_after = now + datetime.timedelta(days=fees.payout_hold_days)

    def start_hold(locked):
        from payments.models import Transfer  # runtime import: orders does not depend on payments at load time
        Transfer.objects.filter(seller_order=locked).update(release_after=release_after)
        locked.shipments.exclude(status=Shipment.DELIVERED).update(status=Shipment.DELIVERED, delivered_at=now)

    return _step(seller_order, SellerOrder.DELIVERED, from_status=SellerOrder.DISPATCHED, actor=actor,
                 override_reason=override_reason, action='SELLER_ORDER_DELIVERED',
                 set_fields=lambda so: {'delivered_at': now, 'return_window_days': fees.return_window_days},
                 after=start_hold, request=request)


def cancel_seller_order(seller_order, *, actor, reason, gateway, override_reason='', system=False,
                        now=None, request=None):
    """Cancel before dispatch: refund the customer for this seller's part, reverse the transfer, restock.

    Claim, refund, finalise. See the module note. Safe to call again after a failure or a crash.
    """
    now = now or timezone.now()
    if not (reason or '').strip():
        raise ValidationError('Give a reason for the cancellation.')
    role = _role(seller_order, actor, override_reason=override_reason or reason, allow_customer=True, system=system)

    # 1. Claim. Short transaction; from here accept, pack, dispatch and deliver refuse this order.
    with transaction.atomic():
        claimed = _locked(seller_order)
        if claimed.status == SellerOrder.CANCELLED:
            return claimed
        if claimed.status not in CANCELLABLE:
            raise ValidationError(f'A {claimed.status.lower()} order cannot be cancelled. Use a return instead.')
        if not claimed.cancel_in_progress:
            claimed.cancel_in_progress = True
            claimed.cancel_started_at = now
            claimed.cancel_reason = reason
            claimed.cancelled_by = role if role in ('SELLER', 'CUSTOMER', 'MASTER', 'SYSTEM') else 'SYSTEM'
            claimed.save(update_fields=['cancel_in_progress', 'cancel_started_at', 'cancel_reason', 'cancelled_by'])

    # 2. Refund. No lock held. Idempotent: a retry finds the refund it already made.
    lines = [(item, item.quantity - item.refunded_quantity) for item in claimed.items.select_related('seller_order')
             if item.quantity - item.refunded_quantity > 0]
    if lines:
        from payments.services import execute_system_refund  # runtime import
        execute_system_refund(claimed.order, lines=lines, reason_code='OTHER', key=f'cancel:{claimed.pk}',
                              note=reason, gateway=gateway)

    # 3. Finalise. Re-check under lock, restock once per item, mark cancelled.
    with transaction.atomic():
        locked = _locked(seller_order)
        if locked.status == SellerOrder.CANCELLED:
            return locked
        if locked.status not in CANCELLABLE or not locked.cancel_in_progress:
            raise ValidationError('This order changed while it was being cancelled. Check it and try again.')
        before = locked.status
        for item in locked.items.select_for_update(of=('self',)).select_related('variant'):
            to_restock = item.quantity - item.restocked_quantity
            if to_restock > 0:
                stock.restock(item.variant, locked.ship_from, to_restock)
                item.restocked_quantity += to_restock
                item.save(update_fields=['restocked_quantity'])
        locked.status = SellerOrder.CANCELLED
        locked.cancel_in_progress = False
        locked.cancel_started_at = None
        locked.cancelled_at = now
        locked.cancel_reason = locked.cancel_reason or reason
        # Whoever claimed the cancellation stays the canceller, even if a scheduled job finishes it.
        locked.cancelled_by = locked.cancelled_by or (role if role in ('SELLER', 'CUSTOMER', 'MASTER', 'SYSTEM') else 'SYSTEM')
        locked.save()
        order = Order.objects.select_for_update().get(pk=locked.order_id)
        if not order.seller_orders.exclude(status=SellerOrder.CANCELLED).exists():
            order.status = Order.CANCELLED
            order.cancelled_at = now
            order.save(update_fields=['status', 'cancelled_at'])
        _audit('SELLER_ORDER_CANCELLED', locked, actor=actor, role=role, before=before, note=reason,
               request=request, extra={'cancelled_by': locked.cancelled_by})
        return locked
