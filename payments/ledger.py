"""Ledger postings. Each business event writes one or more groups of postings, each group in one transaction.

Accounts (all integer paise). Natural sign: assets and costs are debit-normal, liabilities and income
are credit-normal. account_balance() reports each account in its natural sign.

  GATEWAY_HOLDING        money the platform holds for orders (asset)
  CUSTOMER               customer funds not yet allocated; zero after allocation and after refunds
  SELLER_PAYABLE         owed to sellers (liability)
  SELLER_PAID            released to sellers (liability until settled; kept for the invariant)
  PLATFORM_COMMISSION    the platform's commission (income)
  PLATFORM_DISCOUNT_COST discounts the platform funded (cost)
  SHIPPING_COLLECTED     shipping paid by customers (income)

Order invariant, after every event:
  GATEWAY_HOLDING = CUSTOMER + SELLER_PAYABLE + SELLER_PAID + PLATFORM_COMMISSION
                    - PLATFORM_DISCOUNT_COST + SHIPPING_COLLECTED
After allocation, CUSTOMER is zero, so this reduces to:
  GATEWAY_HOLDING = SELLER_PAYABLE + SELLER_PAID + PLATFORM_COMMISSION - PLATFORM_DISCOUNT_COST
(for orders without shipping; with shipping the SHIPPING_COLLECTED term is added).
"""
import uuid

from django.db import transaction
from django.db.models import Q, Sum

from .models import LedgerPosting

ACCOUNTS = (
    'GATEWAY_HOLDING', 'CUSTOMER', 'SELLER_PAYABLE', 'SELLER_PAID', 'PLATFORM_COMMISSION',
    'PLATFORM_DISCOUNT_COST', 'SHIPPING_COLLECTED',
)
CREDIT_NORMAL = frozenset({'CUSTOMER', 'SELLER_PAYABLE', 'SELLER_PAID', 'PLATFORM_COMMISSION', 'SHIPPING_COLLECTED'})


class LedgerError(ValueError):
    pass


def _write_group(*, order, seller_order, posting_type, ref_type, ref_id, rows):
    """rows: (debit_account, credit_account, amount). Zero amounts are skipped. Returns the group id."""
    group_id = uuid.uuid4()
    with transaction.atomic():
        for debit, credit, amount in rows:
            if debit not in ACCOUNTS or credit not in ACCOUNTS:
                raise LedgerError(f'Unknown ledger account: {debit} / {credit}.')
            if amount < 0:
                raise LedgerError('A ledger amount cannot be negative.')
            if amount == 0:
                continue
            LedgerPosting.objects.create(
                group_id=group_id,
                order=order,
                seller_order=seller_order,
                debit_account=debit,
                credit_account=credit,
                amount_paise=amount,
                posting_type=posting_type,
                ref_type=ref_type,
                ref_id=str(ref_id),
            )
    return group_id


def post_capture(order, amount_paise=None):
    """Payment captured: the platform holds the customer's money. The customer account is credited until allocated.

    `amount_paise` defaults to the order total. A late or extra payment passes its own amount and is never
    allocated to order lines; it is refunded in full (see post_plain_refund).
    """
    amount = order.total_paise if amount_paise is None else amount_paise
    return _write_group(
        order=order, seller_order=None, posting_type='CAPTURED', ref_type='order', ref_id=order.pk,
        rows=[('GATEWAY_HOLDING', 'CUSTOMER', amount)],
    )


def post_plain_refund(order, amount_paise, *, ref_id=''):
    """Refund of money that was never allocated to lines (a late or extra payment). Nets the customer to zero."""
    return _write_group(
        order=order, seller_order=None, posting_type='REFUNDED', ref_type='refund', ref_id=ref_id,
        rows=[('CUSTOMER', 'GATEWAY_HOLDING', amount_paise)],
    )


def post_allocation(seller_order):
    """One seller's share of the customer's funds: what they are owed, our commission, and our discount cost."""
    return _write_group(
        order=seller_order.order, seller_order=seller_order, posting_type='ALLOCATED',
        ref_type='seller_order', ref_id=seller_order.pk,
        rows=[
            ('CUSTOMER', 'SELLER_PAYABLE', seller_order.seller_payable_paise),
            ('CUSTOMER', 'PLATFORM_COMMISSION', seller_order.commission_paise),
            ('PLATFORM_DISCOUNT_COST', 'CUSTOMER', seller_order.platform_discount_paise),
        ],
    )


def post_shipping_allocation(order):
    """Shipping paid by the customer is income for the platform (the courier cost comes later)."""
    return _write_group(
        order=order, seller_order=None, posting_type='SHIPPING_ALLOCATED', ref_type='order', ref_id=order.pk,
        rows=[('CUSTOMER', 'SHIPPING_COLLECTED', order.shipping_paise)],
    )


def post_release(seller_order, amount_paise=None):
    """A seller's transfer was released: the amount is now paid to the seller."""
    amount = seller_order.seller_payable_paise if amount_paise is None else amount_paise
    return _write_group(
        order=seller_order.order, seller_order=seller_order, posting_type='RELEASED',
        ref_type='seller_order', ref_id=seller_order.pk,
        rows=[('SELLER_PAYABLE', 'SELLER_PAID', amount)],
    )


def post_refund_components(order, *, refund_paise, seller_reversal_paise, commission_reversal_paise,
                           discount_reversal_paise, released=False, seller_order=None, ref_id=''):
    """Post one refund. The three components come from apportion_refund:

      refund = seller reversal + commission reversal - discount reversal

    Four groups, each balanced: the customer is paid from the holding, the seller's payable (or paid
    amount, if already released) is reduced, the platform's commission is reduced, and the platform's
    discount cost is reduced. Returns the four group ids.
    """
    if refund_paise != seller_reversal_paise + commission_reversal_paise - discount_reversal_paise:
        raise LedgerError('Refund components do not add up to the refund amount.')
    seller_account = 'SELLER_PAID' if released else 'SELLER_PAYABLE'
    common = dict(order=order, seller_order=seller_order, ref_type='refund', ref_id=ref_id)
    return [
        _write_group(posting_type='REFUNDED', rows=[('CUSTOMER', 'GATEWAY_HOLDING', refund_paise)], **common),
        _write_group(posting_type='REVERSED_SELLER', rows=[(seller_account, 'CUSTOMER', seller_reversal_paise)], **common),
        _write_group(posting_type='REVERSED_COMMISSION',
                     rows=[('PLATFORM_COMMISSION', 'CUSTOMER', commission_reversal_paise)], **common),
        _write_group(posting_type='REVERSED_DISCOUNT',
                     rows=[('CUSTOMER', 'PLATFORM_DISCOUNT_COST', discount_reversal_paise)], **common),
    ]


def account_balance(account, *, order=None):
    """Balance of one account in its natural sign (see CREDIT_NORMAL)."""
    query = Q()
    if order is not None:
        query &= Q(order=order)
    debits = LedgerPosting.objects.filter(query, debit_account=account).aggregate(s=Sum('amount_paise'))['s'] or 0
    credits = LedgerPosting.objects.filter(query, credit_account=account).aggregate(s=Sum('amount_paise'))['s'] or 0
    net = debits - credits
    return -net if account in CREDIT_NORMAL else net


def order_invariant_terms(order):
    """The balances the invariant compares, in natural sign."""
    seller_payable = account_balance('SELLER_PAYABLE', order=order)
    seller_paid = account_balance('SELLER_PAID', order=order)
    commission = account_balance('PLATFORM_COMMISSION', order=order)
    discount = account_balance('PLATFORM_DISCOUNT_COST', order=order)
    shipping = account_balance('SHIPPING_COLLECTED', order=order)
    holding = account_balance('GATEWAY_HOLDING', order=order)
    customer = account_balance('CUSTOMER', order=order)
    return {
        'holding': holding,
        'customer': customer,
        'seller_payable': seller_payable,
        'seller_paid': seller_paid,
        'commission': commission,
        'discount': discount,
        'shipping': shipping,
        'right_side': customer + seller_payable + seller_paid + commission - discount + shipping,
    }


def assert_order_invariant(order):
    """Raises LedgerError if GATEWAY_HOLDING does not equal the right-hand side for this order."""
    terms = order_invariant_terms(order)
    if terms['holding'] != terms['right_side']:
        raise LedgerError(f"Order {order.number} does not balance: {terms}")
    return terms
