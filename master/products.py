"""Products: list, detail, moderation actions, and the team's edit page (any product, any status)."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from audit.models import AuditLog
from catalogue import constants as c
from catalogue import services as catalogue
from catalogue.models import CategoryDocumentRequirement, Product, ProductImage, ProductVariant
from catalogue.services import (
    activate_product,
    missing_claim_documents,
    missing_documents,
    stop_product,
)

from seller import selectors as seller_selectors
from seller import services as seller_services
from seller.forms import ImageForm, ProductBasicsForm, ProductDetailsForm, VariantForm
from seller.models import Stock
from seller.products import STEP_LAST, STEP_NAMES, _complete

from . import selectors
from .access import master_required
from .forms import ProductFilterForm, ReasonForm
from .pagination import paginate
from .sellers import _message_text

PRODUCTS_PER_PAGE = 25


def _product_actions(product):
    """Staff actions the transition table allows from this status. Publishing is seller-only."""
    # A submitted product is decided on the review page, with the checklist. There is no shortcut here.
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


# --- the team's edit pages: five steps, any product, any status ---------------------------------------------------
# Same steps as the seller's editor, but every step is open at any time. Edits are saved at once, never change the
# product's status, and are logged as PRODUCT_EDITED_BY_STAFF.

def _step_url(pk, step):
    return reverse('product_edit_step', args=[pk, step])


def _edit_step_redirect(pk, step):
    return redirect(_step_url(pk, step))


def _variant_rows(product):
    stock = {s.variant_id: s.quantity_on_hand for s in Stock.objects.filter(variant__product=product)}
    rows = []
    for variant in product.variants.order_by('pk'):
        rows.append({'variant': variant, 'stock': stock.get(variant.pk, 0), 'form': VariantForm(initial={
            'variant': variant.pk, 'sku': variant.sku, 'label': variant.label, 'price': variant.price_paise / 100,
            'mrp': (variant.mrp_paise / 100) if variant.mrp_paise else None, 'stock': stock.get(variant.pk, 0),
            'gst_rate': variant.gst_rate, 'hsn_code': variant.hsn_code, 'weight_grams': variant.weight_grams,
            'length_mm': variant.length_mm, 'width_mm': variant.width_mm, 'height_mm': variant.height_mm})})
    return rows


def _stepper(product, current):
    done = _complete(product)
    return [{'n': n, 'name': name, 'current': n == current, 'done': bool(done.get(n)) and n != current,
             'url': None if n == current else _step_url(product.pk, n)} for n, name in STEP_NAMES.items()]


def _edit_step(request, product, step, **forms):
    context = {
        'page_title': f'Edit {product.title}', 'active_nav': 'products', 'product': product, 'step': step,
        'step_name': STEP_NAMES[step], 'step_count': STEP_LAST, 'steps': _stepper(product, step)}
    if step == 1:
        context['form'] = forms.get('form') or ProductBasicsForm(categories=seller_selectors.visible_categories(), initial={
            'category': product.category_id, 'title': product.title, 'origin_village': product.origin_village,
            'origin_district': product.origin_district, 'origin_state': product.origin_state,
            'origin_pincode': product.origin_pincode})
    if step == 2:
        context['form'] = forms.get('form') or ProductDetailsForm(initial={
            'description': product.description, 'story': product.story, 'claims': product.claims,
            'regulatory_details': product.regulatory_details})
        context['regulated'] = catalogue.is_regulated(product)
    if step == 3:
        context.update(variants=_variant_rows(product), new_variant_form=forms.get('variant') or VariantForm())
    if step == 4:
        context.update(images=product.images.order_by('sort_order', 'pk'), image_form=forms.get('image') or ImageForm())
    if step == 5:
        context.update(problems=[message for _key, message in catalogue.submit_problems(product)],
                       variants=_variant_rows(product), images=product.images.order_by('sort_order', 'pk'))
    return render(request, f'master/products/edit_step{step}.html', context)


def _staff_product(pk):
    return get_object_or_404(Product.objects.select_related('seller__user', 'category'), pk=pk)


def _staff_run(request, product, operation, success, step):
    try:
        operation()
        messages.success(request, success)
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
    return _edit_step_redirect(product.pk, step)


@master_required
def product_edit_view(request, pk):
    """The old address of the edit page: it opens step 1."""
    return _edit_step_redirect(_staff_product(pk).pk, 1)


@master_required
def product_edit_step_view(request, pk, step):
    product = _staff_product(pk)
    if step not in STEP_NAMES:
        raise Http404
    if request.method == 'POST':
        if step == 1:
            return _save_basics(request, product)
        if step == 2:
            return _save_details(request, product)
        return HttpResponseNotAllowed(['GET'])
    return _edit_step(request, product, step)


def _after_save(request, product, step):
    if request.POST.get('exit'):
        return redirect(reverse('product_detail', args=[product.pk]))
    return _edit_step_redirect(product.pk, step + 1)


def _save_basics(request, product):
    form = ProductBasicsForm(request.POST, categories=seller_selectors.visible_categories())
    if not form.is_valid():
        return _edit_step(request, product, 1, form=form)
    try:
        catalogue.staff_set_category(product, form.cleaned_data['category'], actor=request.user, request=request)
        catalogue.update_product(product, actor=request.user, request=request, staff=True, **form.values())
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
        return _edit_step_redirect(product.pk, 1)
    messages.success(request, 'Basics saved.')
    return _after_save(request, product, 1)


def _save_details(request, product):
    form = ProductDetailsForm(request.POST)
    if not form.is_valid():
        return _edit_step(request, product, 2, form=form)
    try:
        catalogue.update_product(product, actor=request.user, request=request, staff=True, **form.values())
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
        return _edit_step_redirect(product.pk, 2)
    messages.success(request, 'Details saved.')
    return _after_save(request, product, 2)


@master_required
@require_POST
def product_edit_variant_view(request, pk):
    product = _staff_product(pk)
    form = VariantForm(request.POST)
    if not form.is_valid():
        return _edit_step(request, product, 3, variant=form)
    variant_id = form.cleaned_data.get('variant')
    variant = get_object_or_404(ProductVariant, pk=variant_id, product=product) if variant_id else None
    return _staff_run(request, product, lambda: seller_services.save_variant_with_stock(
        product, actor=request.user, variant=variant, stock=form.cleaned_data['stock'], request=request, staff=True,
        **form.fields_for_service()), 'Variant saved.', 3)


@master_required
@require_POST
def product_edit_image_add_view(request, pk):
    product = _staff_product(pk)
    form = ImageForm(request.POST, request.FILES)
    if not form.is_valid():
        return _edit_step(request, product, 4, image=form)
    data = form.cleaned_data
    return _staff_run(request, product, lambda: catalogue.add_product_image(
        product, actor=request.user, file=data['file'], alt_text=data['alt_text'], is_primary=data['is_primary'],
        sort_order=product.images.count(), request=request, staff=True), 'Photo added.', 4)


@master_required
@require_POST
def product_edit_image_primary_view(request, pk, image_pk):
    product = _staff_product(pk)
    image = get_object_or_404(ProductImage, pk=image_pk, product=product)
    return _staff_run(request, product, lambda: catalogue.set_primary_image(
        image, actor=request.user, request=request, staff=True), 'Main photo changed.', 4)


@master_required
@require_POST
def product_edit_image_remove_view(request, pk, image_pk):
    product = _staff_product(pk)
    image = get_object_or_404(ProductImage, pk=image_pk, product=product)
    return _staff_run(request, product, lambda: catalogue.remove_product_image(
        image, actor=request.user, request=request, staff=True), 'Photo removed.', 4)
