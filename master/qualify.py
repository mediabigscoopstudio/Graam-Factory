"""Product qualification: the queue, the review page with its checklist, and the master's decision."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from audit.models import AuditLog
from catalogue import constants as c
from catalogue import services
from catalogue.models import CategoryDocumentRequirement, Category, Product

from . import selectors
from .access import master_required
from .forms import QualifyFilterForm
from .pagination import paginate
from .sellers import _message_text

PER_PAGE = 25


@master_required
def qualify_queue_view(request):
    form = QualifyFilterForm(request.GET or None)
    filters = dict(form.cleaned_data) if form.is_valid() else {}
    page, query = paginate(request, selectors.qualify_queue(filters), PER_PAGE)
    return render(request, 'master/qualify/queue.html', {
        'page_title': 'To qualify', 'active_nav': 'qualify', 'form': form, 'page_obj': page, 'query': query,
        'total': selectors.qualify_count()})


def _review_context(product, request, checklist=None):
    seller = product.seller
    missing_ids = {req.pk for req in services.missing_documents(seller, product.category)}
    requirements = [
        {'requirement': req, 'missing': req.pk in missing_ids}
        for req in CategoryDocumentRequirement.objects.filter(category=product.category, is_mandatory=True)
        .select_related('document_type') if req.applies_to(seller)]
    required = services.required_checklist_keys(product)
    last = (product.review_checklist or {}).get('items', {})
    ticked = checklist if checklist is not None else last
    items = [{'key': key, 'label': label, 'required': key in required, 'ticked': bool(ticked.get(key))}
             for key, label in services.CHECKLIST]
    approved_categories = Category.objects.filter(
        seller_categories__seller=seller, seller_categories__status='APPROVED', is_active=True
    ).exclude(pk=product.category_id).order_by('name')
    return {
        'page_title': f'Review: {product.title}', 'active_nav': 'qualify', 'product': product,
        'variants': product.variants.order_by('pk'), 'images': product.images.order_by('sort_order', 'pk'),
        'requirements': requirements, 'items': items, 'regulated': services.is_regulated(product),
        'missing_claims': services.missing_claim_documents(seller, product.claims) if product.claims else [],
        'rejection_codes': services.REJECTION_CODES, 'other_categories': approved_categories,
        'can_review': product.status == c.PRODUCT_SUBMITTED,
        'timeline': AuditLog.objects.filter(target_app_label='catalogue', target_model='product',
                                            target_id=str(product.pk)).select_related('actor')
        .order_by('-created_at', '-pk')[:30],
    }


@master_required
def product_review_view(request, pk):
    product = get_object_or_404(Product.objects.select_related('seller__user', 'category', 'moderated_by'), pk=pk)
    return render(request, 'master/qualify/review.html', _review_context(product, request))


@require_POST
@master_required
def product_review_submit_view(request, pk):
    product = get_object_or_404(Product.objects.select_related('seller__user', 'category'), pk=pk)
    ticked = {key: request.POST.get(f'check_{key}') == 'on' for key, _label in services.CHECKLIST}
    decision = request.POST.get('decision', '')
    # Send back and reject have their own text box; only the one for this decision counts.
    reason = request.POST.get('reject_note' if decision == 'reject' else 'reason', '')
    try:
        done = services.review_product(
            product, actor=request.user, decision=decision, checklist=ticked,
            reason=reason, reason_code=request.POST.get('reason_code', ''), request=request)
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _message_text(error))
        product.refresh_from_db()
        context = _review_context(product, request, checklist=ticked)
        context['draft_reason'] = request.POST.get('reason', '')
        return render(request, 'master/qualify/review.html', context, status=200)
    messages.success(request, f'Product is now {dict(c.PRODUCT_STATUS_CHOICES)[done.status]}.')
    return redirect(reverse('qualify_queue'))


@require_POST
@master_required
def product_category_change_view(request, pk):
    product = get_object_or_404(Product, pk=pk)
    category = get_object_or_404(Category, pk=request.POST.get('category', '0') or 0)
    try:
        services.change_product_category(product, category, actor=request.user, request=request)
        messages.success(request, f'Category changed to {category.name}.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _message_text(error))
    return redirect(reverse('product_review', args=[pk]))
