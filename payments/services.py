"""Payment services: payout accounts, starting a payment, releasing transfers, refunds.

Every Razorpay call is made through a gateway object passed in (RazorpayGateway in production,
FakeGateway in tests). Our own idempotency key is stored before each call so a retry after a crash
reuses it. Money changes are posted to the ledger in the same transaction as the status change.
"""
import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from audit.services import log_action
from orders.models import FeeConfig, Order, OrderItem, ReturnRequest, SellerOrder
from orders.pricing import apportion_refund, spread_proportionally

from . import ledger
from .gateway import GatewayError, TransferSpec
from .models import Payment, Refund, SellerPayoutAccount, Transfer

STAFF_ROLES = ('ADMIN', 'SUPER_ADMIN')


def seller_can_receive_payouts(seller):
    """True only if the seller has a Razorpay linked account that is ACTIVATED."""
    return SellerPayoutAccount.objects.filter(
        seller=seller, activation_status=SellerPayoutAccount.ACTIVATED,
    ).exists()


def _require_staff(actor):
    if actor is None or actor.staff_role not in STAFF_ROLES:
        raise PermissionDenied('Only admins can do this.')


def _gateway_error(error):
    return ValidationError(f'Payment provider error: {error}')


# --- start a payment -------------------------------------------------------

def start_payment(order, *, gateway):
    """Create the Razorpay order with one held transfer per seller. Safe to call again after a failure."""
    if order.status != Order.PENDING_PAYMENT:
        raise ValidationError('This order is not awaiting payment.')

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.razorpay_order_id:
            return order.payments.order_by('pk').first()

        seller_orders = list(order.seller_orders.select_related('seller'))
        accounts = {}
        for seller_order in seller_orders:
            account = SellerPayoutAccount.objects.filter(seller=seller_order.seller).first()
            if account is None or account.activation_status != SellerPayoutAccount.ACTIVATED or not account.razorpay_account_id:
                raise ValidationError(f'{seller_order.seller} cannot receive payments yet (payout account not active).')
            accounts[seller_order.pk] = account

        payment = order.payments.filter(status=Payment.PENDING).order_by('pk').first()
        if payment is None:
            payment = Payment.objects.create(
                order=order, razorpay_order_id='', status=Payment.PENDING,
                amount_paise=order.total_paise, idempotency_key=uuid.uuid4().hex,
            )
        for seller_order in seller_orders:
            Transfer.objects.get_or_create(
                seller_order=seller_order,
                defaults={'payout_account': accounts[seller_order.pk],
                          'amount_paise': seller_order.seller_payable_paise,
                          'status': Transfer.CREATED},
            )

    specs = [
        TransferSpec(
            account_id=accounts[so.pk].razorpay_account_id,
            amount_paise=so.seller_payable_paise,
            notes={'seller_order_id': str(so.pk)},
        )
        for so in seller_orders
    ]
    try:
        data = gateway.create_order_with_transfers(
            amount_paise=order.total_paise, receipt=order.number, transfers=specs,
            idempotency_key=payment.idempotency_key,
        )
    except GatewayError as error:
        raise _gateway_error(error)

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        order.razorpay_order_id = data['id']
        order.save(update_fields=['razorpay_order_id'])
        payment.razorpay_order_id = data['id']
        payment.save(update_fields=['razorpay_order_id'])
    return payment


# --- payout accounts -------------------------------------------------------

def create_payout_account(seller, *, gateway, email, phone, legal_name, business_type, settlement, actor):
    """Create the seller's linked account. Bank or UPI details go to Razorpay only; we keep the ids and a mask."""
    _require_staff(actor)
    account, _ = SellerPayoutAccount.objects.get_or_create(seller=seller)
    if account.razorpay_account_id:
        raise ValidationError('This seller already has a payout account.')
    key = f'linked-account:{seller.pk}'
    try:
        data = gateway.create_linked_account(
            email=email, phone=phone, legal_business_name=legal_name, business_type=business_type,
            settlement=settlement, idempotency_key=key,
        )
    except GatewayError as error:
        raise _gateway_error(error)
    account.razorpay_account_id = data['id']
    account.activation_status = SellerPayoutAccount.REQUESTED
    account.beneficiary_name = settlement.get('beneficiary_name', '')[:150]
    account.account_last4 = str(settlement.get('account_number', ''))[-4:]
    account.settlement_method = settlement.get('method', '')
    account.save()
    log_action(actor=actor, action='PAYOUT_ACCOUNT_CREATED', target=account,
               after={'activation_status': account.activation_status})
    return account


# --- releasing transfers ---------------------------------------------------

def release_transfer(transfer, *, gateway, actor, reason='', force=False, request=None):
    """Release a held transfer. Refused before delivery unless master forces it with a reason."""
    with transaction.atomic():
        transfer = Transfer.objects.select_for_update().select_related('seller_order').get(pk=transfer.pk)
        seller_order = transfer.seller_order
        if transfer.status != Transfer.ON_HOLD:
            raise ValidationError(f'Only a held transfer can be released (this one is {transfer.status}).')
        if seller_order.status == SellerOrder.CANCELLED:
            raise ValidationError('A cancelled seller order cannot be paid out.')
        if force:
            _require_staff(actor)
            if not reason.strip():
                raise ValidationError('A written reason is needed to release before delivery.')
        elif seller_order.status != SellerOrder.DELIVERED:
            raise ValidationError('The payout is held until this seller order is delivered.')
        if not transfer.razorpay_transfer_id:
            raise ValidationError('This transfer has no Razorpay id yet. Wait for the payment to settle.')

        try:
            gateway.release_transfer(transfer.razorpay_transfer_id)
        except GatewayError as error:
            raise _gateway_error(error)

        transfer.status = Transfer.RELEASED
        transfer.released_at = timezone.now()
        transfer.save(update_fields=['status', 'released_at'])
        ledger.post_release(seller_order)
        log_action(
            actor=actor, action='TRANSFER_RELEASED', target=transfer,
            before={'status': Transfer.ON_HOLD}, after={'status': Transfer.RELEASED, 'forced': force},
            note=reason, request=request,
        )
        return transfer


# --- refunds ---------------------------------------------------------------

REFUND_COUNTING = (Refund.PENDING_APPROVAL, Refund.APPROVED, Refund.PROCESSING, Refund.PROCESSED)


def _order_cash_remaining(order):
    """What the customer can still be refunded: the order total less refunds already made or pending."""
    done = sum(r.amount_paise for r in order.refunds.filter(status__in=REFUND_COUNTING))
    return order.total_paise - done


def _line_remaining(item):
    """Remaining cash on a line, in the components the refund reverses: payable + commission - discount."""
    payable = item.payable_paise - item.reversed_payable_paise
    commission = item.commission_paise - item.reversed_commission_paise
    discount = item.platform_discount_paise - item.reversed_discount_paise
    return payable, commission, discount, payable + commission - discount


def request_refund(order, *, amount_paise, reason_code, note, requested_by, seller_order=None, return_request=None):
    if amount_paise <= 0:
        raise ValidationError('The refund amount must be more than zero.')
    if reason_code not in dict(ReturnRequest.REASON_CODES):
        raise ValidationError('Choose a reason for the refund.')
    payment = order.payments.filter(status=Payment.CAPTURED).order_by('pk').first()
    if payment is None:
        raise ValidationError('This order has no captured payment to refund.')
    if seller_order is not None:
        scope = [item for item in OrderItem.objects.filter(seller_order=seller_order)]
        available = sum(_line_remaining(i)[3] for i in scope)
        if amount_paise > available:
            raise ValidationError(f'Only {available} paise can still be refunded for this seller.')
    remaining = _order_cash_remaining(order)
    if amount_paise > remaining:
        raise ValidationError(f'Only {remaining} paise can still be refunded on this order.')
    refund = Refund.objects.create(
        order=order, seller_order=seller_order, payment=payment, return_request=return_request,
        amount_paise=amount_paise, reason_code=reason_code, note=note,
        status=Refund.PENDING_APPROVAL, initiated_by=requested_by, idempotency_key=uuid.uuid4().hex,
    )
    log_action(actor=requested_by, action='REFUND_REQUESTED', target=refund,
               after={'amount_paise': amount_paise, 'reason_code': reason_code})
    return refund


def _distribute(amount, items):
    """Spread a refund over lines in proportion to each line's remaining cash (largest remainder)."""
    weights = [_line_remaining(item)[3] for item in items]
    return spread_proportionally(amount, weights)


def approve_refund(refund, *, approved_by, gateway, confirm_amount_paise=None, request=None):
    """Approve and execute a refund in three steps, so no database transaction is open during HTTP calls.

    1. Lock and validate, mark PROCESSING, and work out how the amount splits over lines and sellers.
    2. Call the gateway (reverse each seller's share, then refund the payment). On failure, mark FAILED.
    3. Post the ledger and update the lines and transfers.
    Above the confirm threshold the approver must retype the amount.
    """
    _require_staff(approved_by)

    # Step 1: validate and plan.
    with transaction.atomic():
        refund = Refund.objects.select_for_update(of=('self',)).select_related('order', 'payment', 'seller_order').get(pk=refund.pk)
        if refund.status != Refund.PENDING_APPROVAL:
            raise ValidationError(f'This refund is {refund.status} and cannot be approved.')
        config = FeeConfig.current(timezone.now())
        if refund.amount_paise >= config.refund_confirm_threshold_paise and confirm_amount_paise != refund.amount_paise:
            raise ValidationError('Type the refund amount again to confirm it.')
        # _order_cash_remaining counts this refund too; a negative value means other refunds used up the total.
        if _order_cash_remaining(refund.order) < 0:
            raise ValidationError('The order no longer has enough left to refund this amount.')

        items = list(OrderItem.objects.filter(seller_order__order=refund.order)
                     .select_related('seller_order').order_by('seller_order__seller_id', 'pk'))
        if refund.seller_order_id is not None:
            items = [i for i in items if i.seller_order_id == refund.seller_order_id]
        shares = _distribute(refund.amount_paise, items)
        if sum(shares) != refund.amount_paise:
            raise ValidationError('The refund cannot be split across the order lines.')

        plan = []
        reversed_by_seller = {}
        for item, share in zip(items, shares):
            if share == 0:
                continue
            payable, commission, discount, _cash = _line_remaining(item)
            parts = apportion_refund(share, payable_remaining=payable, commission_remaining=commission,
                                     discount_remaining=discount)
            plan.append((item, share, parts))
            reversed_by_seller[item.seller_order_id] = reversed_by_seller.get(item.seller_order_id, 0) + parts.seller_reversal
        # A full refund of the order's remaining cash uses Razorpay's reverse_all instead of per-seller reversals.
        covers_everything = (refund.seller_order_id is None
                             and refund.amount_paise == sum(_line_remaining(i)[3] for i in items))
        transfers = {t.seller_order_id: t for t in Transfer.objects.filter(seller_order_id__in=reversed_by_seller)}

        refund.status = Refund.PROCESSING
        refund.approved_by = approved_by
        refund.save(update_fields=['status', 'approved_by'])

    # Step 2: Razorpay calls. No transaction is open here.
    try:
        if covers_everything:
            gateway.refund_payment(refund.payment.razorpay_payment_id, refund.amount_paise, reverse_all=True,
                                   idempotency_key=refund.idempotency_key)
        else:
            for seller_order_id, amount in reversed_by_seller.items():
                if amount == 0:
                    continue
                transfer = transfers.get(seller_order_id)
                if transfer is None or not transfer.razorpay_transfer_id:
                    raise ValidationError('A seller transfer has no Razorpay id yet. Refund later.')
                gateway.reverse_transfer(transfer.razorpay_transfer_id, amount,
                                         idempotency_key=f'{refund.idempotency_key}:{seller_order_id}')
            gateway.refund_payment(refund.payment.razorpay_payment_id, refund.amount_paise, reverse_all=False,
                                   idempotency_key=refund.idempotency_key)
    except GatewayError as error:
        Refund.objects.filter(pk=refund.pk).update(status=Refund.FAILED)
        raise _gateway_error(error)

    # Step 3: record the money movement.
    with transaction.atomic():
        refund = Refund.objects.select_for_update(of=('self',)).get(pk=refund.pk)
        for item, share, parts in plan:
            transfer = Transfer.objects.filter(seller_order_id=item.seller_order_id).first()
            released = transfer is not None and transfer.status == Transfer.RELEASED
            ledger.post_refund_components(
                refund.order, refund_paise=share, seller_reversal_paise=parts.seller_reversal,
                commission_reversal_paise=parts.commission_reversal,
                discount_reversal_paise=parts.discount_reversal, released=released,
                seller_order=item.seller_order, ref_id=refund.pk,
            )
            item.reversed_payable_paise += parts.seller_reversal
            item.reversed_commission_paise += parts.commission_reversal
            item.reversed_discount_paise += parts.discount_reversal
            item.refunded_paise += share
            item.save(update_fields=['reversed_payable_paise', 'reversed_commission_paise',
                                     'reversed_discount_paise', 'refunded_paise'])
            if transfer is not None and parts.seller_reversal:
                transfer.amount_reversed_paise += parts.seller_reversal
                transfer.status = (Transfer.REVERSED if transfer.amount_reversed_paise == transfer.amount_paise
                                   else Transfer.PARTIALLY_REVERSED)
                transfer.save(update_fields=['amount_reversed_paise', 'status'])

        seller_reversal_total = sum(reversed_by_seller.values())
        refund.reverse_transfer_paise = seller_reversal_total
        refund.save(update_fields=['reverse_transfer_paise'])
        log_action(actor=approved_by, action='REFUND_EXECUTED', target=refund,
                   after={'amount_paise': refund.amount_paise, 'reverse_transfer_paise': seller_reversal_total,
                          'full_order': covers_everything},
                   request=request)
    return refund
