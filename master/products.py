"""Products: list, detail and moderation actions. Content is read-only here; sellers edit."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from audit.models import AuditLog
from catalogue import constants as c
from catalogue.models import CategoryDocumentRequirement, Product
from catalogue.services import (
    activate_product,
    missing_claim_documents,
    missing_documents,
    moderate_product,
    stop_product,
)

from . import selectors
from .access import master_required
from .forms import ProductFilterForm, ReasonForm
from .pagination import paginate
from .sellers import _message_text

PRODUCTS_PER_PAGE = 25


def _product_actions(product):
    """Staff actions the transition table allows from this status. Publishing is seller-only."""
    if product.status == c.PRODUCT_SUBMITTED:
        return [
            {'key': 'approve', 'label': 'Approve product', 'tone': 'lime', 'reason': False},
            {'key': 'needs_changes', 'label': 'Send back for changes', 'tone': 'pink', 'reason': True},
            {'key': 'reject', 'label': 'Reject product', 'tone': 'ink', 'reason': True},
        ]
    if product.status == c.PRODUCT_PAUSED:
        return [{'key': 'activate', 'label': 'Activate (make active)', 'tone': 'lime', 'reason': False}]
    if product.status == c.PRODUCT_LIVE:
        return [{'key': 'stop', 'label': 'Stop (take off the shelf)', 'tone': 'ink', 'reason': True}]
    return []


@master_required
def product_list_view(request):
    form = ProductFilterForm(request.GET or None)
    filters = dict(form.cleaned_data) if form.is_valid() else {}
    products, query = paginate(request, selectors.product_list(filters), PRODUCTS_PER_PAGE)
    return render(request, 'master/products/list.html', {
        'page_title': 'Products',
        'active_nav': 'products',
        'form': form,
        'page_obj': products,
        'query': query,
    })


@master_required
def product_detail_view(request, pk):
    product = get_object_or_404(
        Product.objects.select_related('seller__user', 'category', 'moderated_by'), pk=pk
    )
    seller = product.seller
    missing_ids = {req.pk for req in missing_documents(seller, product.category)}
    requirements = [
        {'requirement': req, 'missing': req.pk in missing_ids}
        for req in CategoryDocumentRequirement.objects.filter(
            category=product.category, is_mandatory=True
        ).select_related('document_type')
        if req.applies_to(seller)
    ]
    timeline = AuditLog.objects.filter(
        target_app_label='catalogue', target_model='product', target_id=str(product.pk)
    ).select_related('actor').order_by('-created_at', '-pk')[:60]
    return render(request, 'master/products/detail.html', {
        'page_title': product.title,
        'active_nav': 'products',
        'product': product,
        'variants': product.variants.order_by('pk'),
        'images': product.images.order_by('sort_order', 'pk'),
        'requirements': requirements,
        'missing_claims': missing_claim_documents(seller, product.claims) if product.claims else [],
        'actions': _product_actions(product),
        'timeline': timeline,
    })


def _product_redirect(pk):
    return redirect(reverse('product_detail', args=[pk]))


@master_required
@require_POST
def product_moderate_view(request, pk):
    product = get_object_or_404(Product, pk=pk)
    decision = request.POST.get('decision', '')
    decisions = {'approve': c.PRODUCT_APPROVED, 'needs_changes': c.PRODUCT_NEEDS_CHANGES, 'reject': c.PRODUCT_REJECTED}
    if decision not in decisions:
        messages.error(request, 'Unknown moderation decision.')
        return _product_redirect(pk)
    reason_needed = decision in ('needs_changes', 'reject')
    form = ReasonForm(request.POST, reason_required=reason_needed, label='Reason for the seller')
    if not form.is_valid():
        messages.error(request, 'A reason for the seller is required.')
        return _product_redirect(pk)
    try:
        moderate_product(product, actor=request.user, decision=decisions[decision],
                         reason=form.cleaned_data['reason'], request=request)
        messages.success(request, f'Product is now {dict(c.PRODUCT_STATUS_CHOICES)[decisions[decision]]}.')
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
    return _product_redirect(pk)


@master_required
@require_POST
def product_activate_view(request, pk):
    product = get_object_or_404(Product, pk=pk)
    try:
        activate_product(product, actor=request.user, request=request)
        messages.success(request, 'Product is now active.')
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
    return _product_redirect(pk)


@master_required
@require_POST
def product_stop_view(request, pk):
    product = get_object_or_404(Product, pk=pk)
    form = ReasonForm(request.POST, reason_required=True, label='Reason')
    if not form.is_valid():
        messages.error(request, 'A reason is required to stop a product.')
        return _product_redirect(pk)
    try:
        stop_product(product, actor=request.user, reason=form.cleaned_data['reason'], request=request)
        messages.success(request, 'Product stopped.')
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
    return _product_redirect(pk)
