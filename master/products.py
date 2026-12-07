"""Products: list, detail, moderation actions, and the team's edit page (any product, any status)."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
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


# --- the team's edit page: any product, in any status ----------------------------------------------------------
# Edits here are saved at once, never change the product's status, and are logged as PRODUCT_EDITED_BY_STAFF.

def _edit_url(pk):
    return redirect(reverse('product_edit', args=[pk]))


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


def _edit_page(request, product, *, status=200, **forms):
    categories = seller_selectors.visible_categories()
    basics = forms.get('basics') or ProductBasicsForm(categories=categories, initial={
        'category': product.category_id, 'title': product.title, 'origin_village': product.origin_village,
        'origin_district': product.origin_district, 'origin_state': product.origin_state,
        'origin_pincode': product.origin_pincode})
    details = forms.get('details') or ProductDetailsForm(initial={
        'description': product.description, 'story': product.story, 'claims': product.claims,
        'regulatory_details': product.regulatory_details})
    return render(request, 'master/products/edit.html', {
        'page_title': f'Edit {product.title}', 'active_nav': 'products', 'product': product,
        'basics': basics, 'details': details, 'variants': _variant_rows(product),
        'new_variant_form': forms.get('variant') or VariantForm(), 'image_form': forms.get('image') or ImageForm(),
        'images': product.images.order_by('sort_order', 'pk')}, status=status)


def _staff_product(pk):
    return get_object_or_404(Product.objects.select_related('seller__user', 'category'), pk=pk)


def _staff_run(request, product, operation, success):
    try:
        operation()
        messages.success(request, success)
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
    return _edit_url(product.pk)


@master_required
def product_edit_view(request, pk):
    return _edit_page(request, _staff_product(pk))


@master_required
@require_POST
def product_edit_basics_view(request, pk):
    product = _staff_product(pk)
    form = ProductBasicsForm(request.POST, categories=seller_selectors.visible_categories())
    if not form.is_valid():
        return _edit_page(request, product, basics=form)

    def operation():
        values = form.values()
        catalogue.staff_set_category(product, form.cleaned_data['category'], actor=request.user, request=request)
        catalogue.update_product(product, actor=request.user, request=request, staff=True, **values)

    return _staff_run(request, product, operation, 'Basics saved.')


@master_required
@require_POST
def product_edit_details_view(request, pk):
    product = _staff_product(pk)
    form = ProductDetailsForm(request.POST)
    if not form.is_valid():
        return _edit_page(request, product, details=form)
    return _staff_run(request, product, lambda: catalogue.update_product(
        product, actor=request.user, request=request, staff=True, **form.values()), 'Details saved.')


@master_required
@require_POST
def product_edit_variant_view(request, pk):
    product = _staff_product(pk)
    form = VariantForm(request.POST)
    if not form.is_valid():
        return _edit_page(request, product, variant=form)
    variant_id = form.cleaned_data.get('variant')
    variant = get_object_or_404(ProductVariant, pk=variant_id, product=product) if variant_id else None
    return _staff_run(request, product, lambda: seller_services.save_variant_with_stock(
        product, actor=request.user, variant=variant, stock=form.cleaned_data['stock'], request=request, staff=True,
        **form.fields_for_service()), 'Variant saved.')


@master_required
@require_POST
def product_edit_image_add_view(request, pk):
    product = _staff_product(pk)
    form = ImageForm(request.POST, request.FILES)
    if not form.is_valid():
        return _edit_page(request, product, image=form)
    data = form.cleaned_data
    return _staff_run(request, product, lambda: catalogue.add_product_image(
        product, actor=request.user, file=data['file'], alt_text=data['alt_text'], is_primary=data['is_primary'],
        sort_order=product.images.count(), request=request, staff=True), 'Photo added.')


@master_required
@require_POST
def product_edit_image_primary_view(request, pk, image_pk):
    product = _staff_product(pk)
    image = get_object_or_404(ProductImage, pk=image_pk, product=product)
    return _staff_run(request, product, lambda: catalogue.set_primary_image(
        image, actor=request.user, request=request, staff=True), 'Main photo changed.')


@master_required
@require_POST
def product_edit_image_remove_view(request, pk, image_pk):
    product = _staff_product(pk)
    image = get_object_or_404(ProductImage, pk=image_pk, product=product)
    return _staff_run(request, product, lambda: catalogue.remove_product_image(
        image, actor=request.user, request=request, staff=True), 'Photo removed.')
