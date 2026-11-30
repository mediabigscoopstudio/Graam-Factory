"""Payment services: payout accounts, starting a payment, transfer ids, releases, refunds.

Rules that run through this file:
- Money actions require is_master_user (accounts.permissions), not a role name. The only exception is the
  seller's own payout-account request, which checks ownership.
- Razorpay calls go through a gateway passed in (RazorpayGateway in production, FakeGateway in tests).
- Creates are looked up before they are made: an order by receipt, a refund or reversal by our notes.
- No database transaction is held during a Razorpay call. Each action is: read and check, call, record.
- Refunds are resumable. Progress is saved after each call; a refund is FAILED only if nothing succeeded.
"""
import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.permissions import is_master_user
from audit.services import log_action
from orders.models import FeeConfig, Order, OrderItem, ReturnRequest, SellerOrder
from orders.pricing import apportion_refund

from . import ledger
from .gateway import GatewayError, TransferSpec, max_transfers_per_order
from .models import Payment, Refund, RefundLine, SellerPayoutAccount, Transfer

REFUND_HOLDING_STATUSES = (Refund.PENDING_APPROVAL, Refund.PROCESSING, Refund.PROCESSED)


def seller_can_receive_payouts(seller):
    """True only if the seller has a Razorpay linked account that is ACTIVATED."""
    return SellerPayoutAccount.objects.filter(
        seller=seller, activation_status=SellerPayoutAccount.ACTIVATED,
    ).exists()


def _require_master(actor):
    if actor is None or not is_master_user(actor):
        raise PermissionDenied('Only the master dashboard can do this.')


def _gateway_error(error):
    return ValidationError(f'Payment provider error: {error}')


# --- payout accounts -----------------------------------------------------------

def _create_linked_account(seller, *, gateway, details, actor, request=None):
    """Create the Razorpay linked account. The row is marked REQUESTED before the call; a retry after an
    unknown outcome refuses, so staff check the Razorpay dashboard instead of creating a duplicate."""
    with transaction.atomic():
        account, _ = SellerPayoutAccount.objects.select_for_update().get_or_create(seller=seller)
        if account.razorpay_account_id:
            raise ValidationError('This seller already has a payout account.')
        if account.activation_status == SellerPayoutAccount.REQUESTED:
            raise ValidationError('A previous attempt may already have created this account. '
                                  'Check the Razorpay dashboard before retrying.')
        account.activation_status = SellerPayoutAccount.REQUESTED
        account.save(update_fields=['activation_status'])
    try:
        data = gateway.create_linked_account(**details)
    except GatewayError as error:
        raise _gateway_error(error)
    settlement = details.get('settlement_accounts', [{}])[0]
    with transaction.atomic():
        account = SellerPayoutAccount.objects.select_for_update().get(pk=account.pk)
        account.razorpay_account_id = data['id']
        account.beneficiary_name = str(settlement.get('beneficiary_name', ''))[:150]
        account.account_last4 = str(settlement.get('account_number', settlement.get('vpa', '')))[-4:]
        account.settlement_method = 'UPI' if 'vpa' in settlement else 'BANK'
        account.save()
        log_action(actor=actor, action='PAYOUT_ACCOUNT_CREATED', target=account,
                   after={'activation_status': account.activation_status}, request=request)
    return account


def seller_request_payout_account(seller, *, actor, gateway, details, request=None):
    """Seller-callable: the seller submits their own payout details. Only the owner may call it."""
    if actor is None or actor.pk != seller.user_id:
        raise PermissionDenied('You can only set up your own payout account.')
    return _create_linked_account(seller, gateway=gateway, details=details, actor=actor, request=request)


def master_create_payout_account(seller, *, actor, gateway, details, request=None):
    """Master-callable: staff create an account on a seller's behalf (for example after an offline check)."""
    _require_master(actor)
    return _create_linked_account(seller, gateway=gateway, details=details, actor=actor, request=request)


# --- starting a payment ------------------------------------------------------

def start_payment(order, *, gateway):
    """Create the Razorpay order with one held transfer per seller. Safe to call again after a failure."""
    if order.status != Order.PENDING_PAYMENT:
        raise ValidationError('This order is not awaiting payment.')
    if order.razorpay_order_id:
        return order.payments.order_by('pk').first()

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.razorpay_order_id:
            return order.payments.order_by('pk').first()
        seller_orders = list(order.seller_orders.select_related('seller'))
        accounts = {}
        for seller_order in seller_orders:
            account = SellerPayoutAccount.objects.filter(seller=seller_order.seller).first()
            if (account is None or account.activation_status != SellerPayoutAccount.ACTIVATED
                    or not account.razorpay_account_id):
                raise ValidationError(f'{seller_order.seller} cannot receive payments yet (payout account not active).')
            accounts[seller_order.pk] = account
        limit = max_transfers_per_order()
        if (limit is None and len(seller_orders) > 1) or (limit is not None and len(seller_orders) > limit):
            raise ValidationError('This cart has more sellers than one payment can carry yet. Split the order.')

        payment = order.payments.filter(status=Payment.PENDING).order_by('pk').first()
        if payment is None:
            payment = Payment.objects.create(order=order, razorpay_order_id='', status=Payment.PENDING,
                                             amount_paise=order.total_paise, idempotency_key=uuid.uuid4().hex)
        for seller_order in seller_orders:
            Transfer.objects.get_or_create(
                seller_order=seller_order,
                defaults={'payout_account': accounts[seller_order.pk],
                          'amount_paise': seller_order.seller_payable_paise, 'status': Transfer.CREATED},
            )

    # Look up first: the receipt is our order number, unique per order.
    try:
        existing = gateway.find_order_by_receipt(order.number)
        if existing is None:
            specs = [TransferSpec(account_id=accounts[so.pk].razorpay_account_id,
                                  amount_paise=so.seller_payable_paise,
                                  notes={'seller_order_id': str(so.pk)})
                     for so in seller_orders]
            existing = gateway.create_order_with_transfers(
                amount_paise=order.total_paise, receipt=order.number, transfers=specs)
    except GatewayError as error:
        raise _gateway_error(error)

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        order.razorpay_order_id = existing['id']
        order.save(update_fields=['razorpay_order_id'])
        payment.razorpay_order_id = existing['id']
        payment.save(update_fields=['razorpay_order_id'])
    return payment


def ensure_transfer_ids(order, *, gateway):
    """Attach Razorpay transfer ids from the order's transfers (no database lock during the call).

    Returns True when every transfer of the order has an id.
    """
    missing = Transfer.objects.filter(seller_order__order=order, razorpay_transfer_id__isnull=True)
    if not missing.exists():
        return True
    if not order.razorpay_order_id:
        return False
    try:
        rows = gateway.fetch_order_transfers(order.razorpay_order_id)
    except GatewayError as error:
        raise _gateway_error(error)
    by_seller_order = {(row.get('notes') or {}).get('seller_order_id'): row for row in rows}
    with transaction.atomic():
        for transfer in Transfer.objects.select_for_update().filter(seller_order__order=order):
            row = by_seller_order.get(str(transfer.seller_order_id))
            if row and not transfer.razorpay_transfer_id:
                transfer.razorpay_transfer_id = row['id']
                transfer.rzp_status = row.get('status', '')
                transfer.save(update_fields=['razorpay_transfer_id', 'rzp_status'])
    return not Transfer.objects.filter(seller_order__order=order, razorpay_transfer_id__isnull=True).exists()


# --- releasing a transfer (three steps, no lock during the call) ---------------

def payout_blockers(seller_order):
    """Why this seller order's payout must wait: an open return, or a refund in flight on this seller's lines.

    Returns a list of short reasons, empty when nothing blocks. Another seller's refund does not count.
    """
    reasons = []
    if ReturnRequest.objects.filter(seller_order=seller_order, status__in=ReturnRequest.OPEN_STATUSES).exists():
        reasons.append('a return is open')
    if RefundLine.objects.filter(order_item__seller_order=seller_order,
                                 refund__status__in=[Refund.PENDING_APPROVAL, Refund.PROCESSING]).exists():
        reasons.append('a refund is in progress')
    return reasons


def release_transfer(transfer, *, gateway, actor=None, reason='', force=False, request=None):
    """Release a held transfer: check, call Razorpay, record. Refused before delivery unless forced by master."""
    if actor is not None:
        _require_master(actor)
    if force:
        _require_master(actor)
        if not (reason or '').strip():
            raise ValidationError('A written reason is needed to release before delivery.')

    transfer = Transfer.objects.select_related('seller_order__order').get(pk=transfer.pk)
    if not transfer.razorpay_transfer_id:
        if not ensure_transfer_ids(transfer.seller_order.order, gateway=gateway):
            raise ValidationError('This transfer has no Razorpay id yet. Try again after the payment settles.')
        transfer.refresh_from_db()

    # Step 1: check (locked briefly, then released before the call).
    with transaction.atomic():
        locked = Transfer.objects.select_for_update().select_related('seller_order').get(pk=transfer.pk)
        if locked.status != Transfer.ON_HOLD:
            raise ValidationError(f'Only a held transfer can be released (this one is {locked.status}).')
        seller_order = locked.seller_order
        if seller_order.status == SellerOrder.CANCELLED:
            raise ValidationError('A cancelled seller order cannot be paid out.')
        if not force and seller_order.status != SellerOrder.DELIVERED:
            raise ValidationError('The payout is held until this seller order is delivered.')
        blockers = payout_blockers(seller_order)
        if blockers:
            raise ValidationError(f'The payout was not released: {" and ".join(blockers)}.')

    # Step 2: Razorpay call. No lock held. Look again immediately before the call: a return or a refund may
    # have started since step 1, even though a forced release is the master's explicit choice.
    blockers = payout_blockers(seller_order)
    if blockers:
        raise ValidationError(f'The payout was not released: {" and ".join(blockers)}.')
    try:
        gateway.release_transfer(transfer.razorpay_transfer_id)
    except GatewayError as error:
        raise _gateway_error(error)

    # Step 3: record. Released money is the transfer amount less what was reversed while held.
    with transaction.atomic():
        locked = Transfer.objects.select_for_update().select_related('seller_order').get(pk=transfer.pk)
        if locked.status != Transfer.ON_HOLD:
            return locked  # another request recorded it first
        locked.status = Transfer.RELEASED
        locked.released_at = timezone.now()
        locked.save(update_fields=['status', 'released_at'])
        amount = locked.amount_paise - locked.amount_reversed_paise
        ledger.post_release(locked.seller_order, amount_paise=amount)
        log_action(actor=actor, action='TRANSFER_RELEASED', target=locked,
                   before={'status': Transfer.ON_HOLD},
                   after={'status': Transfer.RELEASED, 'amount_paise': amount, 'forced': force},
                   note=reason, request=request)
        return locked


# --- refunds --------------------------------------------------------------------

def _order_cash_remaining(order):
    """What the customer can still be refunded: the order total less refunds made or pending."""
    done = sum(r.amount_paise for r in order.refunds.filter(status__in=REFUND_HOLDING_STATUSES))
    return order.total_paise - done


def _line_remaining(item):
    """Remaining (payable, commission, discount, cash) on a line, in the components a refund reverses."""
    payable = item.payable_paise - item.reversed_payable_paise
    commission = item.commission_paise - item.reversed_commission_paise
    discount = item.platform_discount_paise - item.reversed_discount_paise
    return payable, commission, discount, payable + commission - discount


def line_refund_amount(item, quantity):
    """Money for `quantity` units of a line. The last units of a line take all of its remaining cash."""
    remaining_quantity = item.quantity - item.refunded_quantity
    if quantity < 1 or quantity > remaining_quantity:
        raise ValidationError(f'Only {remaining_quantity} unit(s) of {item.product_title} can still be refunded.')
    cash = _line_remaining(item)[3]
    if quantity == remaining_quantity:
        return cash
    return cash * quantity // remaining_quantity


def request_refund(order, *, lines, reason_code, note, requested_by):
    """Create a PENDING_APPROVAL refund from explicit lines: [(order_item, quantity), ...]. Master only.

    There is no way to skip the master check through this function. Refunds caused by a cancellation rule go
    through execute_system_refund, which is the only caller of the private unchecked version.
    """
    _require_master(requested_by)
    return _create_refund(order, lines=lines, reason_code=reason_code, note=note, requested_by=requested_by)


def _create_refund(order, *, lines, reason_code, note, requested_by, idempotency_key=None):
    """Create the refund. No authorisation here: callers (request_refund, execute_system_refund) decide that."""
    if reason_code not in dict(ReturnRequest.REASON_CODES):
        raise ValidationError('Choose a reason for the refund.')
    if not lines:
        raise ValidationError('Choose the items and quantities to refund.')
    payment = order.payments.filter(status=Payment.CAPTURED).order_by('pk').first()
    if payment is None:
        raise ValidationError('This order has no captured payment to refund.')

    seen = set()
    priced = []
    for item, quantity in lines:
        if item.seller_order.order_id != order.pk:
            raise ValidationError('An item does not belong to this order.')
        if item.pk in seen:
            raise ValidationError('Each item can appear once per refund.')
        seen.add(item.pk)
        priced.append((item, int(quantity), line_refund_amount(item, int(quantity))))
    amount = sum(p[2] for p in priced)
    if amount <= 0:
        raise ValidationError('The refund amount must be more than zero.')
    remaining = _order_cash_remaining(order)
    if amount > remaining:
        raise ValidationError(f'Only {remaining} paise can still be refunded on this order.')

    refund = Refund.objects.create(
        order=order, payment=payment, amount_paise=amount, reason_code=reason_code, note=note,
        status=Refund.PENDING_APPROVAL, initiated_by=requested_by, idempotency_key=idempotency_key,
    )
    for item, quantity, line_amount in priced:
        RefundLine.objects.create(refund=refund, order_item=item, quantity=quantity, amount_paise=line_amount)
    log_action(actor=requested_by, action='REFUND_REQUESTED', target=refund,
               after={'amount_paise': amount, 'reason_code': reason_code, 'lines': len(priced)})
    return refund


def create_unallocated_refund(payment, *, note, reason_code='OTHER', initiated_by=None):
    """A late, extra or mismatched payment: refund it in full, with no order lines. Staff approve it."""
    refund = Refund.objects.create(
        order=payment.order, payment=payment, amount_paise=payment.amount_paise, reason_code=reason_code,
        note=note, status=Refund.PENDING_APPROVAL, unallocated=True, initiated_by=initiated_by,
    )
    log_action(actor=initiated_by, action='REFUND_REQUESTED', target=refund,
               after={'amount_paise': refund.amount_paise, 'unallocated': True}, note=note)
    return refund


def _ensure_one_processing(order, refund):
    if Refund.objects.filter(order=order, status=Refund.PROCESSING).exclude(pk=refund.pk).exists():
        raise ValidationError('Another refund on this order is still being processed. Wait for it to finish.')


def approve_refund(refund, *, approved_by, gateway, confirm_amount_paise=None):
    """Approve and execute a refund. Master only. Above the threshold the amount must be typed again."""
    _require_master(approved_by)
    return _approve(refund, approved_by=approved_by, gateway=gateway, confirm_amount_paise=confirm_amount_paise,
                    enforce_threshold=True)


def _approve(refund, *, approved_by, gateway, confirm_amount_paise=None, enforce_threshold=True):
    """Approve and execute. No authorisation here: approve_refund and execute_system_refund decide that."""
    refund = Refund.objects.select_related('order', 'payment').get(pk=refund.pk)
    if refund.status != Refund.PENDING_APPROVAL:
        raise ValidationError(f'This refund is {refund.status} and cannot be approved.')
    config = FeeConfig.current(timezone.now())
    if (enforce_threshold and refund.amount_paise >= config.refund_confirm_threshold_paise
            and confirm_amount_paise != refund.amount_paise):
        raise ValidationError('Type the refund amount again to confirm it.')
    if not refund.unallocated and not refund.lines.exists():
        raise ValidationError('This refund has no lines to refund against. Staff must review it.')
    if not refund.unallocated:
        # Attach transfer ids first (a read from Razorpay, no lock held).
        if not ensure_transfer_ids(refund.order, gateway=gateway):
            raise ValidationError('A seller transfer has no Razorpay id yet. Try again after the payment settles.')

    # Step 1: lock, re-price from the current lines, and mark PROCESSING.
    with transaction.atomic():
        refund = Refund.objects.select_for_update(of=('self',)).select_related('order', 'payment').get(pk=refund.pk)
        if refund.status != Refund.PENDING_APPROVAL:
            raise ValidationError(f'This refund is {refund.status} and cannot be approved.')
        _ensure_one_processing(refund.order, refund)
        if not refund.unallocated:
            list(OrderItem.objects.select_for_update().filter(seller_order__order=refund.order))
            list(Transfer.objects.select_for_update().filter(seller_order__order=refund.order))
            total = 0
            for line in refund.lines.select_related('order_item__seller_order'):
                item = line.order_item
                amount = line_refund_amount(item, line.quantity)
                total += amount
                payable, commission, discount, _cash = _line_remaining(item)
                parts = apportion_refund(amount, payable_remaining=payable, commission_remaining=commission,
                                         discount_remaining=discount)
                line.amount_paise = amount
                line.seller_reversal_paise = parts.seller_reversal
                line.commission_reversal_paise = parts.commission_reversal
                line.discount_reversal_paise = parts.discount_reversal
                line.save()
            if total != refund.amount_paise:
                raise ValidationError('The prices changed since this refund was requested. Request it again.')
            for seller_order_id in set(refund.lines.values_list('order_item__seller_order_id', flat=True)):
                transfer = Transfer.objects.filter(seller_order_id=seller_order_id).first()
                if transfer is None or not transfer.razorpay_transfer_id:
                    raise ValidationError('A seller transfer has no Razorpay id yet. Try again after the payment settles.')
        refund.status = Refund.PROCESSING
        refund.approved_by = approved_by
        refund.last_error = ''
        refund.save(update_fields=['status', 'approved_by', 'last_error'])

    return _execute(refund.pk, gateway=gateway, first_attempt=True)


def resume_refund(refund, *, gateway, actor=None):
    """Continue a PROCESSING refund from where it stopped. Idempotent: lookups happen before each create."""
    if actor is not None:
        _require_master(actor)
    refund = Refund.objects.get(pk=refund.pk)
    if refund.status != Refund.PROCESSING:
        raise ValidationError(f'Only a processing refund can be resumed (this one is {refund.status}).')
    if not refund.unallocated and not ensure_transfer_ids(refund.order, gateway=gateway):
        raise ValidationError('A seller transfer has no Razorpay id yet.')
    return _execute(refund.pk, gateway=gateway, first_attempt=False)


def _required_steps(refund):
    if refund.unallocated:
        return {'refund'}
    sellers = set(refund.lines.filter(seller_reversal_paise__gt=0)
                  .values_list('order_item__seller_order_id', flat=True))
    return {f'reversal:{sid}' for sid in sellers} | {'refund'}


def _execute(refund_id, *, gateway, first_attempt):
    """Steps 2 and 3. Razorpay calls first (no lock), each one's id saved as it succeeds, then the ledger."""
    refund = Refund.objects.select_related('payment').get(pk=refund_id)
    progress = dict(refund.progress or {})
    try:
        if not refund.unallocated:
            by_seller = {}
            for line in refund.lines.select_related('order_item__seller_order'):
                sid = line.order_item.seller_order_id
                by_seller[sid] = by_seller.get(sid, 0) + line.seller_reversal_paise
            for sid, amount in by_seller.items():
                key = f'reversal:{sid}'
                if amount == 0 or key in progress:
                    continue
                transfer = Transfer.objects.get(seller_order_id=sid)
                note = f'{refund.pk}:{sid}'
                found = gateway.find_reversal_by_note(transfer.razorpay_transfer_id, note)
                if found is None:
                    found = gateway.create_reversal(transfer.razorpay_transfer_id, amount, note=note)
                progress[key] = found['id']
                Refund.objects.filter(pk=refund.pk).update(progress=progress)
        if 'refund' not in progress:
            found = gateway.find_refund_by_note(refund.payment.razorpay_payment_id, str(refund.pk))
            if found is None:
                found = gateway.create_refund(refund.payment.razorpay_payment_id, refund.amount_paise,
                                              note=str(refund.pk))
            progress['refund'] = found['id']
            Refund.objects.filter(pk=refund.pk).update(
                progress=progress, razorpay_refund_id=found['id'], rzp_status=found.get('status', ''))
    except GatewayError as error:
        message = str(error)
        if first_attempt and not progress:
            Refund.objects.filter(pk=refund.pk).update(status=Refund.FAILED, last_error=message)
        else:
            Refund.objects.filter(pk=refund.pk).update(last_error=message, progress=progress)
        raise ValidationError(f'Payment provider error: {message}')
    except ValidationError as error:
        Refund.objects.filter(pk=refund.pk).update(last_error=' '.join(error.messages), progress=progress)
        raise

    return _record(refund.pk, progress)


def _record(refund_id, progress):
    """Step 3: post the ledger and update lines and transfers, once, under lock."""
    with transaction.atomic():
        refund = Refund.objects.select_for_update(of=('self',)).select_related('order', 'payment').get(pk=refund_id)
        if refund.ledger_posted:
            return refund
        if not _required_steps(refund).issubset(progress):
            return refund  # some calls are still outstanding; a resume will finish this

        if refund.unallocated:
            ledger.post_capture(refund.order, amount_paise=refund.amount_paise)
            ledger.post_plain_refund(refund.order, refund.amount_paise, ref_id=refund.pk)
        else:
            list(OrderItem.objects.select_for_update().filter(seller_order__order=refund.order))
            list(Transfer.objects.select_for_update().filter(seller_order__order=refund.order))
            total_seller_reversal = 0
            for line in refund.lines.select_related('order_item__seller_order'):
                item = line.order_item
                transfer = Transfer.objects.filter(seller_order_id=item.seller_order_id).first()
                released = transfer is not None and transfer.status == Transfer.RELEASED
                ledger.post_refund_components(
                    refund.order, refund_paise=line.amount_paise,
                    seller_reversal_paise=line.seller_reversal_paise,
                    commission_reversal_paise=line.commission_reversal_paise,
                    discount_reversal_paise=line.discount_reversal_paise,
                    released=released, seller_order=item.seller_order, ref_id=refund.pk,
                )
                item.reversed_payable_paise += line.seller_reversal_paise
                item.reversed_commission_paise += line.commission_reversal_paise
                item.reversed_discount_paise += line.discount_reversal_paise
                item.refunded_paise += line.amount_paise
                item.refunded_quantity += line.quantity
                item.save()
                if transfer is not None and line.seller_reversal_paise:
                    # Reversals are tracked by amount. Status only moves to REVERSED when a held transfer is
                    # fully reversed; a partial reversal leaves the transfer ON_HOLD (or RELEASED) as it was.
                    transfer.amount_reversed_paise += line.seller_reversal_paise
                    if transfer.status == Transfer.ON_HOLD and transfer.amount_reversed_paise == transfer.amount_paise:
                        transfer.status = Transfer.REVERSED
                    transfer.save(update_fields=['amount_reversed_paise', 'status'])
                total_seller_reversal += line.seller_reversal_paise
            refund.reverse_transfer_paise = total_seller_reversal

        refund.status = Refund.PROCESSED
        refund.ledger_posted = True
        refund.save(update_fields=['status', 'ledger_posted', 'reverse_transfer_paise'])
        log_action(actor=refund.approved_by, action='REFUND_EXECUTED', target=refund,
                   after={'amount_paise': refund.amount_paise,
                          'reverse_transfer_paise': refund.reverse_transfer_paise,
                          'razorpay_refund_id': refund.razorpay_refund_id})
        return refund


def execute_system_refund(order, *, lines, reason_code, key, note, gateway, initiated_by=None):
    """Refund the given lines because a rule cancelled them (no person approves it). Safe to call again.

    `key` identifies the cancellation (for example `cancel:<seller_order_id>`). It is stored as the refund's
    unique idempotency_key, so a retry finds the refund it already made: a finished one is returned, a
    PROCESSING one is resumed, a pending one is approved.

    This is the only code path that skips the master check and the retype threshold. It is not exposed to any
    master view; a test checks that nothing outside the cancellation rule can reach it.
    """
    idempotency_key = f'system:{key}'
    existing = Refund.objects.filter(idempotency_key=idempotency_key).first()
    if existing is not None and existing.status == Refund.PROCESSED:
        return existing
    if existing is not None and existing.status == Refund.PROCESSING:
        return resume_refund(existing, gateway=gateway)
    if existing is not None and existing.status == Refund.PENDING_APPROVAL:
        refund = existing
    else:
        if existing is not None:  # FAILED: a new attempt needs a fresh key, and the failed one keeps its own
            Refund.objects.filter(pk=existing.pk).update(idempotency_key=f'{idempotency_key}:failed:{existing.pk}')
        refund = _create_refund(order, lines=lines, reason_code=reason_code, note=note,
                                requested_by=initiated_by, idempotency_key=idempotency_key)
    return _approve(refund, approved_by=initiated_by, gateway=gateway, enforce_threshold=False)
