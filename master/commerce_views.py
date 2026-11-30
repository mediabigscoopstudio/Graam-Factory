"""Master screens for orders, payments, refunds, returns, the ledger and webhooks (Stage 4).

Every view is master-only (`master_required`, which calls accounts.permissions.is_master_user). Screens are
read-only except where a service already exists: approving or resuming a refund, the return decisions, releasing
a transfer, resuming a stuck cancel and retrying a webhook. Business rules stay in the services; these views
only collect the confirmation, call the service, record that the master asked, and show the result.

A money action never changes anything on a GET. It is a POST from a confirmation dialog that states the amount.
"""
import json

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from audit.services import log_action
from orders import fulfilment, returns
from orders.models import Order, ReturnRequest, SellerOrder
from payments import services as payment_services
from payments import webhooks
from payments.gateway import GatewayError
from payments.models import Payment, Refund, Transfer, WebhookEvent

from . import commerce
from .access import master_required
from .forms import OrderFilterForm, StatusFilterForm
from .pagination import paginate

PER_PAGE = 25


# --- shared helpers ----------------------------------------------------------------------------------------

def _text(error):
    if isinstance(error, ValidationError):
        return ' '.join(error.messages)
    return str(error) or error.__class__.__name__


def _gateway(request):
    """The Razorpay gateway, or None after telling the master why there is none."""
    try:
        return commerce.get_gateway()
    except Exception as error:   # missing keys, or a live key without the override
        messages.error(request, f'Razorpay is not available: {_text(error)}')
        return None


def _audited(request, target, action, amount_paise, call, *, done, back):
    """Run a money action. Always writes one audit row saying who asked, for how much, and what came of it.

    `call` returns the result or raises. `done(result)` returns (level, message) for the master to read.
    """
    outcome, level, message = 'ok', messages.SUCCESS, ''
    try:
        result = call()
        level, message = done(result)
        if level != messages.SUCCESS:
            outcome = 'pending'
    except (ValidationError, PermissionDenied, GatewayError) as error:
        outcome, level, message = 'refused', messages.ERROR, _text(error)
    log_action(actor=request.user, action=action, target=target,
               after={'amount_paise': amount_paise, 'outcome': outcome}, note=message[:500], request=request)
    messages.add_message(request, level, message)
    return redirect(back)


def _next(request, default):
    """Where to go back to: the page the button was on, if it is on this site, otherwise `default`."""
    target = request.POST.get('next', '')
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}) and not target.startswith('//'):
        return target
    return default


def _amount_confirmation(request, field='confirm_amount'):
    return commerce.parse_rupees(request.POST.get(field, ''))


# --- orders ------------------------------------------------------------------------------------------------

@master_required
def order_list_view(request):
    form = OrderFilterForm(request.GET or None)
    filters = dict(form.cleaned_data) if form.is_valid() else {}
    page, query = paginate(request, commerce.order_list(filters), PER_PAGE)
    return render(request, 'master/commerce/order_list.html', {
        'page_title': 'Orders', 'active_nav': 'orders', 'form': form, 'page_obj': page, 'query': query})


@master_required
def order_detail_view(request, pk):
    order = get_object_or_404(Order.objects.select_related('customer'), pk=pk)
    seller_orders, payments, refunds, transfers, return_requests = commerce.order_related(order)
    for payment in payments:
        payment.rzp_status = commerce.rzp_payment_status(payment)
    parts = [{'seller_order': so, 'items': list(so.items.all()), 'transfer': transfers.get(so.pk)}
             for so in seller_orders]
    objects = [order, *seller_orders, *payments, *refunds, *return_requests, *transfers.values()]
    return render(request, 'master/commerce/order_detail.html', {
        'page_title': f'Order {order.number}', 'active_nav': 'orders', 'order': order,
        'rzp_order_status': commerce.rzp_order_status(order), 'parts': parts, 'payments': payments,
        'refunds': refunds, 'return_requests': return_requests,
        'timeline': commerce.timeline_for(*objects)[:80],
        'ledger_url': reverse('ledger_order', args=[order.pk])})


# --- payments ----------------------------------------------------------------------------------------------

@master_required
def payment_list_view(request):
    form = StatusFilterForm(request.GET or None, choices=Payment.STATUS_CHOICES,
                            search_label='Order number or Razorpay id')
    filters = dict(form.cleaned_data) if form.is_valid() else {}
    qs = Payment.objects.select_related('order').order_by('-created_at')
    if filters.get('status'):
        qs = qs.filter(status=filters['status'])
    if filters.get('q'):
        q = filters['q'].strip()
        from django.db.models import Q
        qs = qs.filter(Q(order__number__icontains=q) | Q(razorpay_payment_id__icontains=q)
                       | Q(razorpay_order_id__icontains=q))
    page, query = paginate(request, qs, PER_PAGE)
    for payment in page:
        payment.rzp_status = commerce.rzp_payment_status(payment)
    return render(request, 'master/commerce/payment_list.html', {
        'page_title': 'Payments', 'active_nav': 'payments', 'form': form, 'page_obj': page, 'query': query})


@master_required
def payment_detail_view(request, pk):
    payment = get_object_or_404(Payment.objects.select_related('order'), pk=pk)
    events = list(commerce.webhook_events_for_payment(payment)[:50])
    return render(request, 'master/commerce/payment_detail.html', {
        'page_title': f'Payment for {payment.order.number}', 'active_nav': 'payments', 'payment': payment,
        'rzp_status': commerce.rzp_payment_status(payment, events), 'events': events,
        'refunds': payment.refunds.order_by('-created_at'),
        'timeline': commerce.timeline_for(payment)[:40]})


# --- refunds -----------------------------------------------------------------------------------------------

@master_required
def refund_list_view(request):
    form = StatusFilterForm(request.GET or None, choices=Refund.STATUS_CHOICES, search_label='Order number')
    filters = dict(form.cleaned_data) if form.is_valid() else {}
    page, query = paginate(request, commerce.refund_list(filters), PER_PAGE)
    return render(request, 'master/commerce/refund_list.html', {
        'page_title': 'Refunds', 'active_nav': 'refunds', 'form': form, 'page_obj': page, 'query': query})


@master_required
def refund_detail_view(request, pk):
    refund = get_object_or_404(Refund.objects.select_related('order', 'payment', 'approved_by', 'initiated_by',
                                                            'return_request'), pk=pk)
    threshold = commerce.refund_threshold_paise()
    return render(request, 'master/commerce/refund_detail.html', {
        'page_title': f'Refund for {refund.order.number}', 'active_nav': 'refunds', 'refund': refund,
        'lines': refund.lines.select_related('order_item__seller_order__seller'),
        'needs_retype': refund.amount_paise >= threshold, 'threshold': threshold,
        'approve_url': reverse('refund_approve', args=[refund.pk]),
        'approve_body': f'This refunds {_rupees(refund.amount_paise)} to the customer through Razorpay, '
                        f'reverses the seller payout parts, and cannot be undone.',
        'resume_url': reverse('refund_resume', args=[refund.pk]),
        'resume_body': f'This finishes the {_rupees(refund.amount_paise)} refund from where it stopped.',
        'timeline': commerce.timeline_for(refund)[:40]})


@require_POST
@master_required
def refund_approve_view(request, pk):
    refund = get_object_or_404(Refund, pk=pk)
    back = reverse('refund_detail', args=[refund.pk])
    gateway = _gateway(request)
    if gateway is None:
        return redirect(back)
    confirm = _amount_confirmation(request)
    return _audited(
        request, refund, 'MASTER_REFUND_APPROVE', refund.amount_paise,
        lambda: payment_services.approve_refund(refund, approved_by=request.user, gateway=gateway,
                                                confirm_amount_paise=confirm),
        done=lambda r: ((messages.SUCCESS, f'Refund of {_rupees(r.amount_paise)} is done.')
                        if r.status == Refund.PROCESSED else
                        (messages.WARNING, f'The refund is {r.get_status_display().lower()}. Resume it to finish.')),
        back=back)


@require_POST
@master_required
def refund_resume_view(request, pk):
    refund = get_object_or_404(Refund, pk=pk)
    back = reverse('refund_detail', args=[refund.pk])
    gateway = _gateway(request)
    if gateway is None:
        return redirect(back)
    return _audited(
        request, refund, 'MASTER_REFUND_RESUME', refund.amount_paise,
        lambda: payment_services.resume_refund(refund, gateway=gateway, actor=request.user),
        done=lambda r: ((messages.SUCCESS, f'Refund of {_rupees(r.amount_paise)} is done.')
                        if r.status == Refund.PROCESSED else
                        (messages.WARNING, f'The refund is still {r.get_status_display().lower()}.')),
        back=back)


def _rupees(paise):
    from .formatting import format_paise
    return format_paise(paise)


# --- transfers ---------------------------------------------------------------------------------------------

@require_POST
@master_required
def transfer_release_view(request, pk):
    transfer = get_object_or_404(Transfer.objects.select_related('seller_order__order'), pk=pk)
    back = _next(request, reverse('attention'))
    gateway = _gateway(request)
    if gateway is None:
        return redirect(back)
    amount = transfer.amount_paise - transfer.amount_reversed_paise
    return _audited(
        request, transfer, 'MASTER_TRANSFER_RELEASE', amount,
        lambda: payment_services.release_transfer(transfer, gateway=gateway, actor=request.user,
                                                  reason='Released from the Needs attention screen',
                                                  request=request),
        done=lambda t: (messages.SUCCESS, f'Payout of {_rupees(amount)} released.'),
        back=back)


# --- returns -----------------------------------------------------------------------------------------------

@master_required
def return_list_view(request):
    form = StatusFilterForm(request.GET or None, choices=ReturnRequest.STATUS_CHOICES, search_label='Order number')
    filters = dict(form.cleaned_data) if form.is_valid() else {}
    rows = commerce.return_list(filters)
    if filters.get('q'):
        rows = [r for r in rows if filters['q'].strip().lower() in r.seller_order.order.number.lower()]
    page, query = paginate(request, rows, PER_PAGE)
    return render(request, 'master/commerce/return_list.html', {
        'page_title': 'Returns', 'active_nav': 'returns', 'form': form, 'page_obj': page, 'query': query})


@master_required
def return_detail_view(request, pk):
    rr = get_object_or_404(ReturnRequest.objects.select_related('seller_order__order', 'seller_order__seller',
                                                                'requested_by', 'decided_by'), pk=pk)
    threshold = commerce.refund_threshold_paise()
    refund = rr.refunds.order_by('-created_at').first()
    amount = refund.amount_paise if refund and refund.status in (Refund.PENDING_APPROVAL, Refund.PROCESSING) \
        else rr.approved_amount_paise
    requested = commerce.return_lines(rr, 'requested_items')
    return render(request, 'master/commerce/return_detail.html', {
        'page_title': f'Return for {rr.seller_order.order.number}', 'active_nav': 'returns', 'rr': rr,
        'requested': requested, 'approved': commerce.return_lines(rr, 'approved_items'),
        'quantity_choices': {item.pk: range(0, quantity + 1) for item, quantity in requested},
        'checks': rr.checks.select_related('checked_by').order_by('created_at'),
        'refund': refund, 'refund_amount': amount,
        'complete_url': reverse('return_complete', args=[rr.pk]),
        'complete_body': f'This refunds {_rupees(amount)} to the customer through Razorpay and marks the '
                         f'return refunded. It cannot be undone.',
        'needs_retype': bool(amount) and amount >= threshold,
        'can_decide': rr.status in ReturnRequest.DECIDABLE_STATUSES,
        'can_check': rr.status in ReturnRequest.DECIDABLE_STATUSES,
        'can_approve': rr.status == ReturnRequest.CHECK_IN_PROGRESS,
        'can_refund': rr.status == ReturnRequest.APPROVED,
        'timeline': commerce.timeline_for(rr)[:40]})


def _return_back(rr):
    return redirect(reverse('return_detail', args=[rr.pk]))


@require_POST
@master_required
def return_check_view(request, pk):
    rr = get_object_or_404(ReturnRequest, pk=pk)
    try:
        returns.start_check(rr, actor=request.user, note=request.POST.get('note', ''), request=request)
        messages.success(request, 'Check note saved.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _return_back(rr)


@require_POST
@master_required
def return_approve_view(request, pk):
    """Approve all requested lines, or the subset given by the per-line quantities (0 leaves a line out)."""
    rr = get_object_or_404(ReturnRequest, pk=pk)
    lines = None
    if request.POST.get('mode') == 'partial':
        lines = []
        for item, _requested in commerce.return_lines(rr, 'requested_items'):
            try:
                quantity = int(request.POST.get(f'qty_{item.pk}', '0') or 0)
            except ValueError:
                quantity = 0
            if quantity > 0:
                lines.append((item, quantity))
    try:
        if lines is not None and not lines:
            raise ValidationError('Choose at least one unit to approve, or reject the return.')
        done = returns.approve_return(rr, actor=request.user, note=request.POST.get('note', ''), lines=lines,
                                      request=request)
        messages.success(request, f'Return approved for {_rupees(done.approved_amount_paise)}. '
                                  'Complete the refund when you are ready.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _return_back(rr)


@require_POST
@master_required
def return_reject_view(request, pk):
    rr = get_object_or_404(ReturnRequest, pk=pk)
    try:
        returns.reject_return(rr, actor=request.user, reason=request.POST.get('reason', ''), request=request)
        messages.success(request, 'Return rejected. The reason is recorded.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _return_back(rr)


@require_POST
@master_required
def return_complete_view(request, pk):
    rr = get_object_or_404(ReturnRequest, pk=pk)
    back = reverse('return_detail', args=[rr.pk])
    gateway = _gateway(request)
    if gateway is None:
        return redirect(back)
    confirm = _amount_confirmation(request)
    return _audited(
        request, rr, 'MASTER_RETURN_REFUND', rr.approved_amount_paise or 0,
        lambda: returns.complete_refund(rr, actor=request.user, gateway=gateway, confirm_amount_paise=confirm,
                                        request=request),
        done=lambda result: (
            (messages.SUCCESS, f'Refund of {_rupees(result.refund.amount_paise)} is done. Return marked refunded.')
            if result.completed else
            (messages.WARNING, 'The refund is still processing. The return stays approved. Press "Complete refund" '
                               'again to retry.')),
        back=back)


# --- needs attention ---------------------------------------------------------------------------------------

@master_required
def attention_view(request):
    items = commerce.attention_items()
    for so in items['stuck_cancels']:
        so.dlg = f'dlg-cancel-{so.pk.hex}'
        so.resume_url = reverse('cancel_resume', args=[so.pk])
        so.resume_body = (f'This finishes the cancellation of order {so.order.number}: it refunds '
                          f'{_rupees(so.items_paise)} to the customer if that has not happened yet, puts the units '
                          f'back on the shelf and marks the order cancelled.')
    for refund in items['processing_refunds']:
        refund.dlg = f'dlg-refund-{refund.pk.hex}'
        refund.resume_url = reverse('refund_resume', args=[refund.pk])
        refund.resume_body = f'This finishes the {_rupees(refund.amount_paise)} refund from where it stopped.'
    for event in items['failed_webhooks']:
        event.dlg = f'dlg-webhook-{event.pk}'
        event.retry_url = reverse('webhook_retry', args=[event.pk])
    for transfer in items['overdue_transfers']:
        transfer.dlg = f'dlg-transfer-{transfer.pk}'
        transfer.net_paise = transfer.amount_paise - transfer.amount_reversed_paise
        transfer.release_url = reverse('transfer_release', args=[transfer.pk])
        transfer.release_body = (f'This pays {_rupees(transfer.net_paise)} out to the seller through Razorpay. '
                                 f'It cannot be undone.')
    return render(request, 'master/commerce/attention.html', {
        'page_title': 'Needs attention', 'active_nav': 'attention', 'items': items, 'here': request.get_full_path(),
        'transfer_total': len(items['failed_transfers']) + len(items['overdue_transfers']),
        'total': sum(len(rows) for rows in items.values())})


@require_POST
@master_required
def cancel_resume_view(request, pk):
    """Finish a cancellation that was claimed and never completed. Runs as the master, with a written reason."""
    seller_order = get_object_or_404(SellerOrder.objects.select_related('order'), pk=pk)
    back = reverse('attention')
    if not seller_order.cancel_in_progress:
        messages.error(request, 'This order is not being cancelled.')
        return redirect(back)
    gateway = _gateway(request)
    if gateway is None:
        return redirect(back)
    reason = seller_order.cancel_reason or 'Cancellation resumed from Needs attention'
    return _audited(
        request, seller_order, 'MASTER_CANCEL_RESUME', seller_order.items_paise,
        lambda: fulfilment.cancel_seller_order(seller_order, actor=request.user, reason=reason, gateway=gateway,
                                               override_reason='Resumed from the Needs attention screen',
                                               request=request),
        done=lambda so: (messages.SUCCESS, f'Cancellation finished for order {seller_order.order.number}.'),
        back=back)


# --- ledger ------------------------------------------------------------------------------------------------

@master_required
def ledger_list_view(request):
    rows = commerce.ledger_overview()
    failing = [r for r in rows if not r['balanced']]
    page, query = paginate(request, rows, PER_PAGE)
    return render(request, 'master/commerce/ledger_list.html', {
        'page_title': 'Ledger', 'active_nav': 'ledger', 'page_obj': page, 'query': query,
        'failing': failing, 'checked': len(rows)})


@master_required
def ledger_order_view(request, pk):
    order = get_object_or_404(Order, pk=pk)
    terms, balanced, postings = commerce.ledger_for_order(order)
    return render(request, 'master/commerce/ledger_order.html', {
        'page_title': f'Ledger for {order.number}', 'active_nav': 'ledger', 'order': order, 'terms': terms,
        'balanced': balanced, 'difference': terms['holding'] - terms['right_side'], 'postings': postings})


# --- webhooks ----------------------------------------------------------------------------------------------

@master_required
def webhook_list_view(request):
    form = StatusFilterForm(request.GET or None, choices=WebhookEvent.STATUS_CHOICES,
                            search_label='Event type or id')
    filters = dict(form.cleaned_data) if form.is_valid() else {}
    page, query = paginate(request, commerce.webhook_list(filters), PER_PAGE)
    for event in page:
        event.dlg = f'dlg-webhook-{event.pk}'
        event.retry_url = reverse('webhook_retry', args=[event.pk])
    return render(request, 'master/commerce/webhook_list.html', {
        'page_title': 'Webhooks', 'active_nav': 'webhooks', 'form': form, 'page_obj': page, 'query': query,
        'counts': commerce.webhook_status_counts(),
        'here': request.get_full_path()})


@master_required
def webhook_detail_view(request, pk):
    event = get_object_or_404(WebhookEvent, pk=pk)
    return render(request, 'master/commerce/webhook_detail.html', {
        'page_title': event.event_type or 'Webhook', 'active_nav': 'webhooks', 'event': event,
        'retry_url': reverse('webhook_retry', args=[event.pk]),
        'payload_text': json.dumps(event.payload, indent=2, sort_keys=True),
        'timeline': commerce.timeline_for(event)[:20]})


@require_POST
@master_required
def webhook_retry_view(request, pk):
    event = get_object_or_404(WebhookEvent, pk=pk)
    back = _next(request, reverse('webhook_detail', args=[pk]))
    try:
        outcome = webhooks.retry_event(event, actor=request.user, request=request)
        messages.success(request, f'Event processed: {outcome.lower().replace("_", " ")}.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return redirect(back)
