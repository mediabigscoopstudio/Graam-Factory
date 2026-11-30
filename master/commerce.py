"""Read-side helpers for the Stage 4 master screens: orders, payments, refunds, returns, ledger, webhooks.

Nothing here calls Razorpay. "Razorpay's status" is what we already stored: `rzp_status` on a refund or a
transfer, and, for payments and orders, what the latest webhook said. Where we do not know it, the screens
say so instead of guessing.
"""
import datetime
import decimal

from django.db.models import Count, Q, Sum
from django.utils import timezone

from audit.models import AuditLog
from orders.management.commands.resume_stuck_cancels import stuck_cancels
from orders.models import FeeConfig, Order, ReturnRequest, SellerOrder
from payments import ledger
from payments.models import LedgerPosting, Payment, Refund, Transfer, WebhookEvent
from payments.services import payout_blockers

# A transfer still held this long after it was due means the scheduled release did not work.
OVERDUE_AFTER = datetime.timedelta(hours=1)


def get_gateway():
    """The real Razorpay gateway. Tests patch this name. Raises RuntimeError if keys are missing."""
    from payments.gateway import RazorpayGateway
    return RazorpayGateway()


def parse_rupees(text):
    """'2850' or '2,850.50' to paise. None when blank or not an exact amount of paise."""
    text = (text or '').replace(',', '').strip()
    if not text:
        return None
    try:
        value = decimal.Decimal(text) * 100
    except decimal.InvalidOperation:
        return None
    if value != value.to_integral_value() or value < 0:
        return None
    return int(value)


def refund_threshold_paise(now=None):
    return FeeConfig.current(now or timezone.now()).refund_confirm_threshold_paise


# --- Razorpay status, where known ------------------------------------------------------------------------

def _entity(event, kind):
    return ((event.payload or {}).get('payload') or {}).get(kind, {}).get('entity') or {}


def webhook_events_for_payment(payment):
    """Every stored webhook that mentions this payment's Razorpay order or payment, newest first."""
    query = (Q(payload__payload__order__entity__id=payment.razorpay_order_id)
             | Q(payload__payload__payment__entity__order_id=payment.razorpay_order_id))
    if payment.razorpay_payment_id:
        query |= (Q(payload__payload__payment__entity__id=payment.razorpay_payment_id)
                  | Q(payload__payload__refund__entity__payment_id=payment.razorpay_payment_id))
    return WebhookEvent.objects.filter(query).order_by('-received_at', '-pk')


def rzp_payment_status(payment, events=None):
    """What Razorpay last said about this payment (from webhooks), or None if we never heard."""
    events = events if events is not None else webhook_events_for_payment(payment)
    for event in events:
        entity = _entity(event, 'payment')
        if entity.get('status') and entity.get('id') == payment.razorpay_payment_id:
            return entity['status']
    return None


def rzp_order_status(order):
    """'paid' when Razorpay has told us so, 'created' when only the order exists there, else None."""
    if not order.razorpay_order_id:
        return None
    heard_paid = WebhookEvent.objects.filter(
        event_type='order.paid', payload__payload__order__entity__id=order.razorpay_order_id).exists()
    return 'paid' if heard_paid else 'created'


# --- orders ------------------------------------------------------------------------------------------------

def order_list(filters):
    qs = Order.objects.select_related('customer').order_by('-placed_at')
    if filters.get('status'):
        qs = qs.filter(status=filters['status'])
    if filters.get('seller_status'):
        qs = qs.filter(seller_orders__status=filters['seller_status']).distinct()
    if filters.get('q'):
        q = filters['q'].strip()
        qs = qs.filter(Q(number__icontains=q) | Q(customer__email__icontains=q)
                       | Q(seller_orders__seller__business_name__icontains=q)).distinct()
    return qs


def timeline_for(*objects):
    """Audit rows about any of these objects, newest first."""
    query = Q()
    for obj in objects:
        query |= Q(target_app_label=obj._meta.app_label, target_model=obj._meta.model_name, target_id=str(obj.pk))
    if not query:
        return AuditLog.objects.none()
    return AuditLog.objects.filter(query).select_related('actor').order_by('-created_at', '-pk')


def order_related(order):
    """Everything attached to an order, for its detail page and timeline."""
    seller_orders = list(order.seller_orders.select_related('seller__user').prefetch_related('items').order_by('pk'))
    payments = list(order.payments.order_by('-created_at'))
    refunds = list(order.refunds.select_related('payment').order_by('-created_at'))
    transfers = {t.seller_order_id: t for t in Transfer.objects.filter(seller_order__in=seller_orders)}
    returns = list(ReturnRequest.objects.filter(seller_order__in=seller_orders).order_by('-created_at'))
    return seller_orders, payments, refunds, transfers, returns


# --- refunds -----------------------------------------------------------------------------------------------

def refund_list(filters):
    qs = Refund.objects.select_related('order', 'payment', 'approved_by')
    if filters.get('status'):
        qs = qs.filter(status=filters['status'])
    if filters.get('q'):
        qs = qs.filter(Q(order__number__icontains=filters['q'].strip()))
    # PENDING_APPROVAL and PROCESSING first: they are the ones waiting for a person.
    rank = {Refund.PENDING_APPROVAL: 0, Refund.PROCESSING: 1}
    return sorted(qs, key=lambda r: (rank.get(r.status, 2), -r.created_at.timestamp()))


# --- returns -----------------------------------------------------------------------------------------------

def return_list(filters):
    qs = ReturnRequest.objects.select_related('seller_order__order', 'seller_order__seller', 'requested_by')
    if filters.get('status'):
        qs = qs.filter(status=filters['status'])
    rank = {ReturnRequest.REQUESTED: 0, ReturnRequest.CHECK_IN_PROGRESS: 1, ReturnRequest.APPROVED: 2}
    return sorted(qs, key=lambda r: (rank.get(r.status, 3), r.created_at))


def return_lines(return_request, which):
    """Resolve requested_items / approved_items into [(OrderItem, quantity)] for display and forms."""
    from orders.models import OrderItem
    entries = getattr(return_request, which) or []
    items = {str(i.pk): i for i in OrderItem.objects.filter(pk__in=[e['order_item'] for e in entries])}
    return [(items[e['order_item']], e['quantity']) for e in entries if e['order_item'] in items]


# --- needs attention ---------------------------------------------------------------------------------------

def overdue_transfers(now=None):
    """Held transfers that are due, delivered, unblocked, and still not released an hour after they were due."""
    now = now or timezone.now()
    due = (Transfer.objects.filter(status=Transfer.ON_HOLD, seller_order__status=SellerOrder.DELIVERED,
                                   release_after__lte=now - OVERDUE_AFTER)
           .select_related('seller_order__order', 'seller_order__seller'))
    return [t for t in due if not payout_blockers(t.seller_order)]


def attention_items(now=None):
    now = now or timezone.now()
    return {
        'stuck_cancels': list(stuck_cancels(now)),
        'processing_refunds': list(Refund.objects.filter(status=Refund.PROCESSING)
                                   .select_related('order').order_by('created_at')),
        'needs_review': list(WebhookEvent.objects.filter(status=WebhookEvent.NEEDS_REVIEW).order_by('-received_at')),
        'failed_webhooks': list(WebhookEvent.objects.filter(status=WebhookEvent.FAILED).order_by('-received_at')),
        'failed_transfers': list(Transfer.objects.filter(status=Transfer.FAILED)
                                 .select_related('seller_order__order', 'seller_order__seller')),
        'overdue_transfers': overdue_transfers(now),
    }


def attention_count(now=None):
    return sum(len(rows) for rows in attention_items(now).values())


# --- ledger ------------------------------------------------------------------------------------------------

def ledger_overview():
    """One row per order that has postings, with the invariant checked. Pilot scale: computed in Python from
    one grouped query per side, so a failing order cannot hide behind a total."""
    debits, credits = {}, {}
    for row in LedgerPosting.objects.values('order_id', 'debit_account').annotate(total=Sum('amount_paise')):
        debits[(row['order_id'], row['debit_account'])] = row['total']
    for row in LedgerPosting.objects.values('order_id', 'credit_account').annotate(total=Sum('amount_paise')):
        credits[(row['order_id'], row['credit_account'])] = row['total']
    order_ids = {key[0] for key in list(debits) + list(credits)}
    orders = {o.pk: o for o in Order.objects.filter(pk__in=order_ids)}

    def balance(order_id, account):
        net = debits.get((order_id, account), 0) - credits.get((order_id, account), 0)
        return -net if account in ledger.CREDIT_NORMAL else net

    rows = []
    for order_id, order in orders.items():
        holding = balance(order_id, 'GATEWAY_HOLDING')
        right = (balance(order_id, 'CUSTOMER') + balance(order_id, 'SELLER_PAYABLE') + balance(order_id, 'SELLER_PAID')
                 + balance(order_id, 'PLATFORM_COMMISSION') - balance(order_id, 'PLATFORM_DISCOUNT_COST')
                 + balance(order_id, 'SHIPPING_COLLECTED'))
        rows.append({'order': order, 'holding': holding, 'right_side': right, 'balanced': holding == right,
                     'difference': holding - right})
    rows.sort(key=lambda r: (r['balanced'], -r['order'].placed_at.timestamp()))   # failing orders first
    return rows


def ledger_for_order(order):
    terms = ledger.order_invariant_terms(order)
    postings = LedgerPosting.objects.filter(order=order).order_by('created_at', 'pk')
    return terms, terms['holding'] == terms['right_side'], postings


# --- webhooks ----------------------------------------------------------------------------------------------

def webhook_list(filters):
    qs = WebhookEvent.objects.order_by('-received_at', '-pk')
    if filters.get('status'):
        qs = qs.filter(status=filters['status'])
    if filters.get('q'):
        qs = qs.filter(Q(event_type__icontains=filters['q'].strip()) | Q(event_id__icontains=filters['q'].strip()))
    return qs


def webhook_status_counts():
    return dict(WebhookEvent.objects.values_list('status').annotate(n=Count('pk')))
