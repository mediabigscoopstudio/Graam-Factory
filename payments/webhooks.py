"""Razorpay webhooks. Verified, stored by event id, processed once, and safe to retry.

A failed event is stored as FAILED with its error and the view returns 500, so Razorpay retries.
`retry_failed_webhooks` re-runs the same handler later (for example when a transfer event arrived
before the payment event it depends on).
"""
import datetime
import hashlib
import json

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from audit.services import log_action
from orders import stock
from orders.models import FeeConfig, Order, SellerOrder

from . import ledger
from .models import Payment, Refund, SellerPayoutAccount, Transfer, WebhookEvent

TRANSFER_STATUS = {
    'created': Transfer.CREATED,
    'pending': Transfer.CREATED,
    'processed': Transfer.PROCESSED,
    'failed': Transfer.FAILED,
    'partially_reversed': Transfer.PARTIALLY_REVERSED,
    'reversed': Transfer.REVERSED,
}


class WaitingForRelatedEvent(LookupError):
    """The event refers to something we have not seen yet. It stays FAILED and is retried."""


def _entity(payload, *path):
    node = payload.get('payload', {})
    for key in path:
        node = node.get(key, {})
    return node.get('entity', {}) if isinstance(node, dict) else {}


def _mark_paid(order, payment_entity):
    if order.status == Order.PAID:
        return WebhookEvent.IGNORED
    if order.status != Order.PENDING_PAYMENT:
        raise ValidationError(f'Payment received for an order that is {order.status}. Staff must review it.')
    if payment_entity and int(payment_entity.get('amount', order.total_paise)) != order.total_paise:
        raise ValidationError('The captured amount does not match the order total.')

    now = timezone.now()
    config = FeeConfig.current(now)
    payment = order.payments.filter(status=Payment.PENDING).order_by('pk').first() or order.payments.order_by('pk').first()
    if payment is not None:
        payment.status = Payment.CAPTURED
        payment.razorpay_payment_id = payment_entity.get('id', payment.razorpay_payment_id) or None
        payment.method = payment_entity.get('method', '')[:20]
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
               after={'total_paise': order.total_paise, 'payment_id': payment_entity.get('id', '')})
    return WebhookEvent.PROCESSED


def _on_payment_captured(payload):
    payment_entity = _entity(payload, 'payment')
    order = Order.objects.select_for_update().filter(razorpay_order_id=payment_entity.get('order_id')).first()
    if order is None:
        raise WaitingForRelatedEvent('Payment for an order we have not seen yet.')
    return _mark_paid(order, payment_entity)


def _on_order_paid(payload):
    order_entity = _entity(payload, 'order')
    order = Order.objects.select_for_update().filter(razorpay_order_id=order_entity.get('id')).first()
    if order is None:
        raise WaitingForRelatedEvent('Order paid for an order we have not seen yet.')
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
    return WebhookEvent.PROCESSED


def _on_transfer(payload):
    entity = _entity(payload, 'transfer')
    seller_order_id = (entity.get('notes') or {}).get('seller_order_id')
    transfer = Transfer.objects.select_for_update().filter(seller_order_id=seller_order_id).first() if seller_order_id else None
    if transfer is None:
        raise WaitingForRelatedEvent('Transfer for a seller order we have not linked yet.')
    if transfer.seller_order.order.status != Order.PAID:
        raise WaitingForRelatedEvent('Transfer event arrived before the payment was captured.')
    transfer.razorpay_transfer_id = entity.get('id') or transfer.razorpay_transfer_id
    transfer.rzp_status = entity.get('status', '')
    transfer.rzp_settlement_status = entity.get('settlement_status', '')
    mapped = TRANSFER_STATUS.get(entity.get('status', ''))
    if mapped is not None and mapped != Transfer.CREATED:  # 'created' never moves a transfer backwards
        transfer.status = mapped
    transfer.amount_reversed_paise = max(transfer.amount_reversed_paise, int(entity.get('amount_reversed', 0)))
    transfer.save()
    return WebhookEvent.PROCESSED


def _on_refund(payload):
    entity = _entity(payload, 'refund')
    refund = Refund.objects.select_for_update().filter(razorpay_refund_id=entity.get('id')).first()
    if refund is None:
        raise WaitingForRelatedEvent('Refund we have not recorded yet.')
    event = payload.get('event', '')
    if event == 'refund.processed':
        refund.status = Refund.PROCESSED
    elif event == 'refund.created' and refund.status == Refund.APPROVED:
        refund.status = Refund.PROCESSING
    refund.save(update_fields=['status'])
    return WebhookEvent.PROCESSED


def _on_route_product(payload, event_type):
    entity = _entity(payload, 'product')
    account_id = entity.get('account_id') or entity.get('id')
    account = SellerPayoutAccount.objects.filter(razorpay_account_id=account_id).first()
    if account is None:
        raise WaitingForRelatedEvent('Linked account we have not recorded yet.')
    mapping = {
        'product.route.activated': SellerPayoutAccount.ACTIVATED,
        'product.route.needs_clarification': SellerPayoutAccount.NEEDS_CLARIFICATION,
        'product.route.under_review': SellerPayoutAccount.UNDER_REVIEW,
    }
    account.activation_status = mapping[event_type]
    if event_type == 'product.route.needs_clarification':
        account.needs_clarification_reason = str(entity.get('requirements', ''))[:2000]
    if event_type == 'product.route.activated':
        account.activated_at = timezone.now()
    account.save()
    return WebhookEvent.PROCESSED


HANDLERS = {
    'payment.captured': _on_payment_captured,
    'order.paid': _on_order_paid,
    'payment.failed': _on_payment_failed,
    'transfer.processed': _on_transfer,
    'transfer.failed': _on_transfer,
    'transfer.reversed': _on_transfer,
    'refund.created': _on_refund,
    'refund.processed': _on_refund,
}


def dispatch(event_type, payload):
    handler = HANDLERS.get(event_type)
    if handler is not None:
        return handler(payload)
    if event_type in ('product.route.activated', 'product.route.needs_clarification', 'product.route.under_review'):
        return _on_route_product(payload, event_type)
    return WebhookEvent.IGNORED


def event_key(raw_body, header_event_id):
    return header_event_id or hashlib.sha256(raw_body).hexdigest()


def process_event(event):
    """Run the handler for a stored event once. Raises on failure; the caller records it."""
    with transaction.atomic():
        outcome = dispatch(event.event_type, event.payload)
        event.status = outcome
        event.processed_at = timezone.now()
        event.attempts += 1
        event.error = ''
        event.save(update_fields=['status', 'processed_at', 'attempts', 'error'])
    return outcome


def receive(raw_body, *, signature, header_event_id, gateway):
    """Verify, store and process one webhook. Returns (http_status, message)."""
    if not gateway.verify_webhook_signature(raw_body, signature):
        return 400, 'invalid signature'
    try:
        payload = json.loads(raw_body)
    except ValueError:
        return 400, 'invalid body'
    event, created = WebhookEvent.objects.get_or_create(
        source='RAZORPAY', event_id=event_key(raw_body, header_event_id),
        defaults={'event_type': payload.get('event', ''), 'payload': payload},
    )
    if not created and event.status in (WebhookEvent.PROCESSED, WebhookEvent.IGNORED):
        return 200, 'already processed'
    try:
        process_event(event)
    except Exception as error:  # the event is recorded as FAILED and Razorpay retries
        event.status = WebhookEvent.FAILED
        event.error = f'{type(error).__name__}: {error}'[:2000]
        event.attempts += 1
        event.save(update_fields=['status', 'error', 'attempts'])
        return 500, 'processing failed'
    return 200, 'ok'


def retry_failed(gateway=None):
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
