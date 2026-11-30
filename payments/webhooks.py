"""Razorpay webhooks: verify, store by event id, process once, record every outcome.

Outcomes:
- PROCESSED: handled.
- IGNORED: a duplicate, or an event type we do not act on.
- NEEDS_REVIEW: the event is valid but a person must decide (a late, extra or mismatched payment,
  or an order that is already settled). The payment is recorded and a full refund waits for approval.
  The view returns 200. Retrying cannot fix these, so they are never retried.
- FAILED: something we are waiting on has not arrived yet (for example a transfer event before the
  payment event). The view returns 500 so Razorpay retries, and retry_failed_webhooks re-runs it.

Transfer events never move a held transfer out of ON_HOLD. Our own actions and failed or reversed events
drive transfer status. The raw Razorpay status is stored for display and reconciliation.
"""
import datetime
import hashlib
import json

from django.db import transaction
from django.utils import timezone

from audit.services import log_action
from orders import stock
from orders.models import FeeConfig, Order, SellerOrder
from payments.gateway import verify_webhook_signature

from . import ledger
from .models import Payment, Refund, SellerPayoutAccount, Transfer, WebhookEvent
from .services import create_unallocated_refund


class WaitingForRelatedEvent(LookupError):
    """The event refers to something not yet recorded. A retry can fix it, so the view returns 500."""


def _entity(payload, *path):
    node = payload.get('payload', {})
    for key in path:
        node = node.get(key, {})
    return node.get('entity', {}) if isinstance(node, dict) else {}


def _record_late_payment(order, payment_entity, amount, reason):
    """A payment we cannot allocate to lines: record it, and ask for a full refund to be approved."""
    payment_id = payment_entity.get('id') or None
    payment = Payment.objects.create(
        order=order, razorpay_order_id=order.razorpay_order_id or '', razorpay_payment_id=payment_id,
        status=Payment.CAPTURED, amount_paise=amount, method=str(payment_entity.get('method', ''))[:20],
        captured_at=timezone.now(),
    )
    create_unallocated_refund(payment, note=reason)
    log_action(actor=None, action='PAYMENT_NEEDS_REVIEW', target=order,
               after={'payment_id': payment_id or '', 'amount_paise': amount}, note=reason)
    return WebhookEvent.NEEDS_REVIEW, reason


def _mark_paid(order, payment_entity):
    payment_id = payment_entity.get('id')
    amount = int(payment_entity.get('amount', order.total_paise))
    if payment_id and Payment.objects.filter(razorpay_payment_id=payment_id).exists():
        return WebhookEvent.IGNORED, 'payment already recorded'
    if order.status == Order.PAID:
        return _record_late_payment(order, payment_entity, amount, 'A second payment arrived for a paid order.')
    if order.status != Order.PENDING_PAYMENT:
        return _record_late_payment(order, payment_entity, amount,
                                    f'Payment arrived after the order was {order.status}.')
    if amount != order.total_paise:
        return _record_late_payment(order, payment_entity, amount,
                                    'The captured amount does not match the order total.')

    now = timezone.now()
    config = FeeConfig.current(now)
    payment = order.payments.filter(status=Payment.PENDING).order_by('pk').first()
    if payment is None:
        payment = Payment.objects.create(order=order, razorpay_order_id=order.razorpay_order_id or '',
                                         status=Payment.PENDING, amount_paise=order.total_paise)
    payment.status = Payment.CAPTURED
    payment.razorpay_payment_id = payment_id or None
    payment.method = str(payment_entity.get('method', ''))[:20]
    payment.captured_at = now
    payment.save()

    order.status = Order.PAID
    order.paid_at = now
    order.save(update_fields=['status', 'paid_at'])
    for seller_order in order.seller_orders.all():
        seller_order.status = SellerOrder.PAID
        seller_order.accept_by = now + datetime.timedelta(hours=config.accept_within_hours)
        seller_order.save(update_fields=['status', 'accept_by'])
    Transfer.objects.filter(seller_order__order=order, status=Transfer.CREATED).update(status=Transfer.ON_HOLD)

    stock.consume_order_stock(order)
    ledger.post_capture(order)
    for seller_order in order.seller_orders.all():
        ledger.post_allocation(seller_order)
    ledger.post_shipping_allocation(order)
    log_action(actor=None, action='ORDER_PAID', target=order,
               after={'total_paise': order.total_paise, 'payment_id': payment_id or ''})
    return WebhookEvent.PROCESSED, ''


def _on_payment_captured(payload):
    payment_entity = _entity(payload, 'payment')
    order = Order.objects.select_for_update().filter(razorpay_order_id=payment_entity.get('order_id')).first()
    if order is None:
        raise WaitingForRelatedEvent('Payment for an order we have not recorded yet.')
    return _mark_paid(order, payment_entity)


def _on_order_paid(payload):
    order_entity = _entity(payload, 'order')
    order = Order.objects.select_for_update().filter(razorpay_order_id=order_entity.get('id')).first()
    if order is None:
        raise WaitingForRelatedEvent('Order paid for an order we have not recorded yet.')
    return _mark_paid(order, _entity(payload, 'payment'))


def _on_payment_failed(payload):
    payment_entity = _entity(payload, 'payment')
    payment = Payment.objects.filter(razorpay_order_id=payment_entity.get('order_id')).first()
    if payment is not None and payment.status == Payment.PENDING:
        payment.status = Payment.FAILED
        payment.razorpay_payment_id = payment_entity.get('id') or None
        payment.failure_code = (payment_entity.get('error_code') or '')[:60]
        payment.failure_description = (payment_entity.get('error_description') or '')[:300]
        payment.save()
    return WebhookEvent.PROCESSED, ''


def _on_transfer(payload, event_type):
    entity = _entity(payload, 'transfer')
    seller_order_id = (entity.get('notes') or {}).get('seller_order_id')
    transfer = (Transfer.objects.select_for_update().select_related('seller_order__order')
                .filter(seller_order_id=seller_order_id).first()) if seller_order_id else None
    if transfer is None:
        raise WaitingForRelatedEvent('Transfer for a seller order we have not linked yet.')
    if transfer.seller_order.order.status != Order.PAID:
        raise WaitingForRelatedEvent('Transfer event arrived before the payment was captured.')
    transfer.razorpay_transfer_id = entity.get('id') or transfer.razorpay_transfer_id
    transfer.rzp_status = entity.get('status', '')
    transfer.rzp_settlement_status = entity.get('settlement_status', '')
    if event_type == 'transfer.failed' and transfer.status != Transfer.REVERSED:
        transfer.status = Transfer.FAILED
    transfer.save()
    return WebhookEvent.PROCESSED, ''


def _on_refund(payload):
    entity = _entity(payload, 'refund')
    notes_id = (entity.get('notes') or {}).get('gf_refund_id')
    refund = Refund.objects.filter(razorpay_refund_id=entity.get('id')).first()
    if refund is None and notes_id:
        refund = Refund.objects.filter(pk=notes_id).first()
    if refund is None:
        raise WaitingForRelatedEvent('Refund we have not recorded yet.')
    refund.razorpay_refund_id = refund.razorpay_refund_id or entity.get('id')
    refund.rzp_status = entity.get('status', '')
    refund.save(update_fields=['razorpay_refund_id', 'rzp_status'])
    return WebhookEvent.PROCESSED, ''


def _on_route_product(payload, event_type):
    entity = _entity(payload, 'product')
    account_id = entity.get('account_id') or entity.get('id')
    account = SellerPayoutAccount.objects.filter(razorpay_account_id=account_id).first()
    if account is None:
        raise WaitingForRelatedEvent('Linked account we have not recorded yet.')
    account.activation_status = {
        'product.route.activated': SellerPayoutAccount.ACTIVATED,
        'product.route.needs_clarification': SellerPayoutAccount.NEEDS_CLARIFICATION,
        'product.route.under_review': SellerPayoutAccount.UNDER_REVIEW,
    }[event_type]
    if event_type == 'product.route.needs_clarification':
        account.needs_clarification_reason = str(entity.get('requirements', ''))[:2000]
    if event_type == 'product.route.activated':
        account.activated_at = timezone.now()
    account.save()
    return WebhookEvent.PROCESSED, ''


ROUTE_EVENTS = ('product.route.activated', 'product.route.needs_clarification', 'product.route.under_review')


def dispatch(event_type, payload):
    """Returns (outcome, note)."""
    if event_type in ('payment.captured',):
        return _on_payment_captured(payload)
    if event_type == 'order.paid':
        return _on_order_paid(payload)
    if event_type == 'payment.failed':
        return _on_payment_failed(payload)
    if event_type in ('transfer.processed', 'transfer.failed'):
        return _on_transfer(payload, event_type)
    if event_type in ('refund.created', 'refund.processed'):
        return _on_refund(payload)
    if event_type in ROUTE_EVENTS:
        return _on_route_product(payload, event_type)
    return WebhookEvent.IGNORED, 'not an event we act on'


def event_key(raw_body, header_event_id):
    return header_event_id or hashlib.sha256(raw_body).hexdigest()


def process_event(event):
    """Run the handler once. Raises for events that must be retried; returns the stored outcome otherwise."""
    with transaction.atomic():
        outcome, note = dispatch(event.event_type, event.payload)
        event.status = outcome
        event.error = note[:2000] if outcome == WebhookEvent.NEEDS_REVIEW else ''
        event.processed_at = timezone.now()
        event.attempts += 1
        event.save(update_fields=['status', 'error', 'processed_at', 'attempts'])
    return outcome


def receive(raw_body, *, signature, header_event_id, secret):
    """Verify, store and process one webhook. Returns (http_status, message). Needs only the webhook secret."""
    if not verify_webhook_signature(secret, raw_body, signature):
        return 400, 'invalid signature'
    try:
        payload = json.loads(raw_body)
    except ValueError:
        return 400, 'invalid body'
    event, created = WebhookEvent.objects.get_or_create(
        source='RAZORPAY', event_id=event_key(raw_body, header_event_id),
        defaults={'event_type': payload.get('event', ''), 'payload': payload},
    )
    if not created and event.status in (WebhookEvent.PROCESSED, WebhookEvent.IGNORED, WebhookEvent.NEEDS_REVIEW):
        return 200, 'already processed'
    try:
        outcome = process_event(event)
    except Exception as error:  # waiting for something we have not seen: store it and let Razorpay retry
        event.status = WebhookEvent.FAILED
        event.error = f'{type(error).__name__}: {error}'[:2000]
        event.attempts += 1
        event.save(update_fields=['status', 'error', 'attempts'])
        return 500, 'waiting or failed; retry'
    if outcome == WebhookEvent.NEEDS_REVIEW:
        return 200, 'needs review'
    return 200, 'ok'


def retry_failed():
    """Re-run every FAILED event once. Returns the number that now succeed."""
    succeeded = 0
    for event in WebhookEvent.objects.filter(status=WebhookEvent.FAILED).order_by('received_at'):
        try:
            process_event(event)
            succeeded += 1
        except Exception as error:
            event.error = f'{type(error).__name__}: {error}'[:2000]
            event.attempts += 1
            event.save(update_fields=['error', 'attempts'])
    return succeeded


def retry_event(event, *, actor, request=None):
    """Re-run one stored webhook event from the master dashboard. Master only. Writes an audit row either way.

    Only a FAILED event can be retried: PROCESSED, IGNORED and NEEDS_REVIEW ones have been dealt with or need a
    person. Returns the stored outcome. Raises ValidationError with the reason if it still cannot be processed.
    """
    from django.core.exceptions import PermissionDenied, ValidationError

    from accounts.permissions import is_master_user
    from audit.services import log_action
    if actor is None or not is_master_user(actor):
        raise PermissionDenied('Only the master dashboard can retry a webhook.')
    event = WebhookEvent.objects.get(pk=event.pk)
    if event.status != WebhookEvent.FAILED:
        raise ValidationError(f'Only a failed event can be retried (this one is {event.status}).')
    try:
        outcome = process_event(event)
    except Exception as error:
        event.error = f'{type(error).__name__}: {error}'[:2000]
        event.attempts += 1
        event.save(update_fields=['error', 'attempts'])
        log_action(actor=actor, action='WEBHOOK_RETRY_FAILED', target=event, after={'error': event.error[:200]},
                   request=request)
        raise ValidationError(f'Still failing: {event.error[:200]}')
    log_action(actor=actor, action='WEBHOOK_RETRIED', target=event, after={'status': outcome}, request=request)
    return outcome
