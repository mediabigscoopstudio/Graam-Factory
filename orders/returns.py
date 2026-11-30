"""Return workflow: open, check, approve or reject, refund. Staff decide; nothing is approved automatically.

A customer can open a return on a DELIVERED seller order within `return_window_days` of delivery. While a
return is open, the seller's payout is not released (release_due_payouts skips it). Approval is by lines
(item and quantity); the refund amount comes from those lines through the payments refund services.
"""
import datetime

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.permissions import is_master_user
from audit.services import log_action

from .models import FeeConfig, OrderItem, ReturnCheck, ReturnRequest, SellerOrder

OPEN_STATUSES = (ReturnRequest.REQUESTED, ReturnRequest.CHECK_IN_PROGRESS)


def _require_staff(actor):
    if actor is None or not is_master_user(actor):
        raise PermissionDenied('Only the master dashboard can decide returns.')


def _lines(seller_order, raw_lines):
    """Validate [(item_or_id, quantity)] against this seller order. Returns [(item, quantity)]."""
    if not raw_lines:
        raise ValidationError('Choose the items and quantities to return.')
    result, seen = [], set()
    for entry, quantity in raw_lines:
        item_id = str(getattr(entry, 'pk', entry))
        item = OrderItem.objects.filter(pk=item_id, seller_order=seller_order).first()
        if item is None:
            raise ValidationError('An item does not belong to this order.')
        if item.pk in seen:
            raise ValidationError('Each item can appear once in a return.')
        seen.add(item.pk)
        remaining = item.quantity - item.refunded_quantity
        if int(quantity) < 1 or int(quantity) > remaining:
            raise ValidationError(f'Only {remaining} unit(s) of {item.product_title} can be returned.')
        result.append((item, int(quantity)))
    return result


def open_return_request(seller_order, *, requested_by, reason_code, customer_note, lines, now=None, request=None):
    now = now or timezone.now()
    seller_order = SellerOrder.objects.select_related('order').get(pk=seller_order.pk)
    if requested_by is None or requested_by.pk != seller_order.order.customer_id:
        raise PermissionDenied('Only the customer who placed the order can open a return.')
    if reason_code not in dict(ReturnRequest.REASON_CODES):
        raise ValidationError('Choose a reason for the return.')
    if seller_order.status != SellerOrder.DELIVERED or seller_order.delivered_at is None:
        raise ValidationError('A return can only be opened after the order is delivered.')
    window = datetime.timedelta(days=FeeConfig.current(now).return_window_days)
    if now > seller_order.delivered_at + window:
        raise ValidationError('The return window for this order has closed.')
    if seller_order.return_requests.filter(status__in=OPEN_STATUSES).exists():
        raise ValidationError('A return is already open for this order.')
    checked = _lines(seller_order, lines)
    with transaction.atomic():
        return_request = ReturnRequest.objects.create(
            seller_order=seller_order, requested_by=requested_by, reason_code=reason_code,
            customer_note=customer_note, status=ReturnRequest.REQUESTED,
            items=[{'order_item': str(item.pk), 'quantity': quantity} for item, quantity in checked],
        )
        log_action(actor=requested_by, action='RETURN_OPENED', target=return_request,
                   after={'status': return_request.status, 'reason_code': reason_code}, request=request)
    return return_request


def start_check(return_request, *, actor, note, request=None):
    """Staff add a check note. The first note moves the return to CHECK_IN_PROGRESS."""
    _require_staff(actor)
    if not (note or '').strip():
        raise ValidationError('Write what you found.')
    with transaction.atomic():
        rr = ReturnRequest.objects.select_for_update().get(pk=return_request.pk)
        if rr.status not in OPEN_STATUSES:
            raise ValidationError(f'This return is {rr.status} and cannot be checked.')
        ReturnCheck.objects.create(return_request=rr, checked_by=actor, note=note)
        before = rr.status
        rr.status = ReturnRequest.CHECK_IN_PROGRESS
        rr.save(update_fields=['status'])
        log_action(actor=actor, action='RETURN_CHECK_ADDED', target=rr, before={'status': before},
                   after={'status': rr.status}, request=request)
    return rr


def _approved_amount(seller_order, lines):
    from payments.services import _line_amount  # runtime import: the refund amount is priced by payments
    return sum(_line_amount(item, quantity) for item, quantity in lines)


def approve_return(return_request, *, actor, note='', lines=None, request=None):
    """Staff approve all requested lines, or a subset (`lines`). The amount comes from the approved lines."""
    _require_staff(actor)
    with transaction.atomic():
        rr = ReturnRequest.objects.select_for_update().select_related('seller_order').get(pk=return_request.pk)
        if rr.status != ReturnRequest.CHECK_IN_PROGRESS:
            raise ValidationError('Add a check note before approving. Returns are never approved automatically.')
        requested = {entry['order_item']: entry['quantity'] for entry in rr.items}
        chosen = lines if lines is not None else [(pk, qty) for pk, qty in requested.items()]
        checked = _lines(rr.seller_order, chosen)
        for item, quantity in checked:
            if quantity > requested.get(str(item.pk), 0):
                raise ValidationError('You cannot approve more than the customer asked to return.')
        before = rr.status
        rr.items = [{'order_item': str(item.pk), 'quantity': quantity} for item, quantity in checked]
        rr.approved_amount_paise = _approved_amount(rr.seller_order, checked)
        rr.status = ReturnRequest.APPROVED
        rr.decision_note = note
        rr.decided_by = actor
        rr.decided_at = timezone.now()
        rr.save()
        log_action(actor=actor, action='RETURN_APPROVED', target=rr, before={'status': before},
                   after={'status': rr.status, 'approved_amount_paise': rr.approved_amount_paise},
                   note=note, request=request)
    return rr


def reject_return(return_request, *, actor, reason, request=None):
    _require_staff(actor)
    if not (reason or '').strip():
        raise ValidationError('Give the customer a reason.')
    with transaction.atomic():
        rr = ReturnRequest.objects.select_for_update().get(pk=return_request.pk)
        if rr.status not in OPEN_STATUSES:
            raise ValidationError(f'This return is {rr.status} and cannot be rejected.')
        before = rr.status
        rr.status = ReturnRequest.REJECTED
        rr.decision_note = reason
        rr.decided_by = actor
        rr.decided_at = timezone.now()
        rr.save()
        log_action(actor=actor, action='RETURN_REJECTED', target=rr, before={'status': before},
                   after={'status': rr.status}, note=reason, request=request)
    return rr


def complete_refund(return_request, *, actor, gateway, confirm_amount_paise=None, request=None):
    """Refund an approved return through the payments refund services (master only, retype above the threshold)."""
    _require_staff(actor)
    from payments.models import Refund  # runtime imports: orders does not depend on payments at load time
    from payments.services import approve_refund, request_refund, resume_refund
    rr = ReturnRequest.objects.select_related('seller_order__order').get(pk=return_request.pk)
    if rr.status != ReturnRequest.APPROVED:
        raise ValidationError('Only an approved return can be refunded.')
    # A retry (for example after the amount was not retyped) reuses the refund already made for this return.
    refund = rr.refunds.filter(status__in=[Refund.PENDING_APPROVAL, Refund.PROCESSING]).order_by('-created_at').first()
    if refund is None:
        lines = _lines(rr.seller_order, [(entry['order_item'], entry['quantity']) for entry in rr.items])
        refund = request_refund(rr.seller_order.order, lines=lines, reason_code=rr.reason_code,
                                note=f'Return {rr.pk}. {rr.decision_note}'.strip(), requested_by=actor)
        refund.return_request = rr
        refund.save(update_fields=['return_request'])
    if refund.status == Refund.PROCESSING:
        refund = resume_refund(refund, gateway=gateway, actor=actor)
    else:
        refund = approve_refund(refund, approved_by=actor, gateway=gateway, confirm_amount_paise=confirm_amount_paise)
    with transaction.atomic():
        rr = ReturnRequest.objects.select_for_update().get(pk=rr.pk)
        rr.status = ReturnRequest.REFUNDED
        rr.save(update_fields=['status'])
        log_action(actor=actor, action='RETURN_REFUNDED', target=rr, after={'refund_id': str(refund.pk)},
                   request=request)
    return rr
