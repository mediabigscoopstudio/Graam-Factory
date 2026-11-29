"""Ledger postings. Each business event writes one group of postings in one transaction.

Accounts (all integer paise):
  GATEWAY_HOLDING        money the platform holds for the order (debit = in)
  CUSTOMER               customer funds received, until allocated (credit = in)
  SELLER_PAYABLE         owed to sellers (credit = owed)
  SELLER_PAID            released to sellers (credit = paid)
  PLATFORM_COMMISSION    platform's commission (credit = earned)
  PLATFORM_DISCOUNT_COST discounts the platform funded (debit = cost)
  CUSTOMER_REFUNDED      refunds paid to customers (debit = paid)
  SELLER_REVERSAL        money pulled back from sellers (credit = pulled back)

Equation for a paid order, per seller: customer paid = seller payable + commission - platform discount.
"""
import uuid

from django.db import transaction

from .models import LedgerPosting

ACCOUNTS = (
    'GATEWAY_HOLDING', 'CUSTOMER', 'SELLER_PAYABLE', 'SELLER_PAID', 'PLATFORM_COMMISSION',
    'PLATFORM_DISCOUNT_COST', 'CUSTOMER_REFUNDED', 'SELLER_REVERSAL',
)


class LedgerError(ValueError):
    pass


def _write_group(*, order, seller_order, posting_type, ref_type, ref_id, rows):
    """rows: (debit_account, credit_account, amount). Zero amounts are skipped."""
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


def post_capture(order):
    """Payment captured: the customer's money is now held by the platform."""
    return _write_group(
        order=order, seller_order=None, posting_type='CAPTURED', ref_type='order', ref_id=order.pk,
        rows=[('GATEWAY_HOLDING', 'CUSTOMER', order.total_paise)],
    )


def post_allocation(seller_order):
    """Split one seller's share of the held money into what they are owed, our commission and our discount cost."""
    return _write_group(
        order=seller_order.order, seller_order=seller_order, posting_type='ALLOCATED',
        ref_type='seller_order', ref_id=seller_order.pk,
        rows=[
            ('CUSTOMER', 'SELLER_PAYABLE', seller_order.seller_payable_paise),
            ('CUSTOMER', 'PLATFORM_COMMISSION', seller_order.commission_paise),
            ('PLATFORM_DISCOUNT_COST', 'CUSTOMER', seller_order.platform_discount_paise),
        ],
    )


def post_release(seller_order, amount_paise=None):
    """A seller's transfer was released: the amount is now paid to the seller."""
    amount = seller_order.seller_payable_paise if amount_paise is None else amount_paise
    return _write_group(
        order=seller_order.order, seller_order=seller_order, posting_type='RELEASED',
        ref_type='seller_order', ref_id=seller_order.pk,
        rows=[('SELLER_PAYABLE', 'SELLER_PAID', amount)],
    )


def post_refund(order, amount_paise, *, seller_order=None, ref_id=''):
    """Money refunded to the customer, taken from the held funds."""
    return _write_group(
        order=order, seller_order=seller_order, posting_type='REFUNDED', ref_type='refund', ref_id=ref_id,
        rows=[('CUSTOMER_REFUNDED', 'GATEWAY_HOLDING', amount_paise)],
    )


def post_reversal(seller_order, amount_paise, *, released, ref_id=''):
    """Money pulled back from a seller. If already released, it comes out of SELLER_PAID."""
    source = 'SELLER_PAID' if released else 'SELLER_PAYABLE'
    return _write_group(
        order=seller_order.order, seller_order=seller_order, posting_type='REVERSED',
        ref_type='refund', ref_id=ref_id,
        rows=[(source, 'SELLER_REVERSAL', amount_paise)],
    )


# Liability, income and clearing accounts have a credit balance. Reports show them as positive.
CREDIT_NORMAL = frozenset({
    'CUSTOMER', 'SELLER_PAYABLE', 'SELLER_PAID', 'PLATFORM_COMMISSION', 'SELLER_REVERSAL',
})


def account_balance(account, *, order=None):
    """Balance of one account in its natural sign: assets and costs as debits, liabilities and income as credits."""
    from django.db.models import Q, Sum

    query = Q()
    if order is not None:
        query &= Q(order=order)
    debits = LedgerPosting.objects.filter(query, debit_account=account).aggregate(s=Sum('amount_paise'))['s'] or 0
    credits = LedgerPosting.objects.filter(query, credit_account=account).aggregate(s=Sum('amount_paise'))['s'] or 0
    net = debits - credits
    return -net if account in CREDIT_NORMAL else net
