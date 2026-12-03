"""The seller's product screens. Every action calls catalogue.services or seller.services; no rule lives here."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from audit.models import AuditLog
from catalogue import constants as c
from catalogue import services as catalogue
from catalogue.models import Product, ProductImage, ProductVariant
from accounts.models import SellerProfile

from . import selectors, services
from .access import approved_seller_required as seller_required
from .forms import ImageForm, ProductForm, VariantForm
from .models import Stock


def _text(error):
    return ' '.join(error.messages) if isinstance(error, ValidationError) else str(error)


def _own_product(request, pk):
    """A product of this seller, or a 404. Another seller's product looks like a product that does not exist."""
    return get_object_or_404(Product.objects.select_related('category__parent'), pk=pk, seller=request.seller)


def _detail(product):
    return redirect(reverse('product_detail', args=[product.pk]))


def _run(request, product, operation, success):
    try:
        operation()
        messages.success(request, success)
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _detail(product)


@seller_required
def product_list_view(request):
    return render(request, 'seller/products/list.html', {
        'page_title': 'Products', 'active_nav': 'products', 'products': selectors.seller_products(request.seller)})


@seller_required
def product_create_view(request):
    categories = selectors.product_categories(request.seller)
    form = ProductForm(request.POST or None, categories=categories)
    if request.method == 'POST' and form.is_valid():
        try:
            product = catalogue.create_product(request.seller, form.cleaned_data['category'], actor=request.user,
                                               request=request, **form.product_fields())
            messages.success(request, 'Draft saved. Add at least one variant and one photo, then submit it.')
            return _detail(product)
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _text(error))
    return render(request, 'seller/products/create.html', {
        'page_title': 'Add a product', 'active_nav': 'products', 'form': form, 'has_categories': categories.exists()})


def _outcome(product):
    """What the master decided last: the reason, the code and the checklist, for the seller to read."""
    record = product.review_checklist or {}
    if not record.get('items'):
        return None
    labels = catalogue.CHECKLIST_LABELS
    return {
        'decision': record.get('decision'), 'reason': product.rejection_reason,
        'code': dict(catalogue.REJECTION_CODES).get(product.rejection_code, ''),
        'checks': [(labels[key], bool(record['items'].get(key)), key in record.get('required', []))
                   for key in labels if key in record['items']],
        'at': product.moderated_at,
    }


def _context(request, product, *, edit_form=None, variant_forms=None, image_form=None):
    editable = product.status in catalogue.EDITABLE_WITHOUT_RESUBMIT | catalogue.EDITABLE_WITH_RESUBMIT
    seller = request.seller
    initial = {f: getattr(product, f) for f in ('title', 'story', 'description', 'origin_village', 'origin_district',
                                                'origin_state', 'origin_pincode', 'regulatory_details', 'claims')}
    form = edit_form or ProductForm(initial=initial)
    form.fields.pop('category', None)
    stock = {s.variant_id: s.quantity_on_hand for s in Stock.objects.filter(variant__product=product)}
    variants = []
    for variant in product.variants.order_by('pk'):
        variants.append({'variant': variant, 'stock': stock.get(variant.pk, 0), 'form': VariantForm(initial={
            'variant': variant.pk, 'sku': variant.sku, 'label': variant.label, 'price': variant.price_paise / 100,
            'mrp': (variant.mrp_paise / 100) if variant.mrp_paise else None, 'stock': stock.get(variant.pk, 0),
            'gst_rate': variant.gst_rate, 'hsn_code': variant.hsn_code, 'weight_grams': variant.weight_grams,
            'length_mm': variant.length_mm, 'width_mm': variant.width_mm, 'height_mm': variant.height_mm})})
    return {
        'page_title': product.title, 'active_nav': 'products', 'product': product, 'form': form, 'editable': editable,
        'resubmits': product.status in catalogue.EDITABLE_WITH_RESUBMIT, 'variants': variants,
        'new_variant_form': variant_forms or VariantForm(), 'image_form': image_form or ImageForm(),
        'images': product.images.order_by('sort_order', 'pk'),
        'outcome': _outcome(product), 'regulated': catalogue.is_regulated(product),
        'can_submit': product.status in (c.PRODUCT_DRAFT, c.PRODUCT_NEEDS_CHANGES),
        'can_publish': product.status == c.PRODUCT_APPROVED,
        'seller_approved': seller.approval_status == SellerProfile.APPROVAL_APPROVED,
        'has_pickup': seller.ship_from_addresses.filter(is_default=True, is_active=True).exists(),
        'timeline': AuditLog.objects.filter(target_app_label='catalogue', target_model='product',
                                            target_id=str(product.pk)).select_related('actor')
        .order_by('-created_at', '-pk')[:15],
    }


@seller_required
def product_detail_view(request, pk):
    product = _own_product(request, pk)
    return render(request, 'seller/products/detail.html', _context(request, product))


@require_POST
@seller_required
def product_edit_view(request, pk):
    product = _own_product(request, pk)
    form = ProductForm(request.POST, categories=selectors.product_categories(request.seller))
    form.fields.pop('category')
    if not form.is_valid():
        return render(request, 'seller/products/detail.html', _context(request, product, edit_form=form))
    return _run(request, product, lambda: catalogue.update_product(
        product, actor=request.user, request=request, **form.product_fields()),
        'Saved. A live or approved product goes back for review when its details change.')


@require_POST
@seller_required
def variant_save_view(request, pk):
    product = _own_product(request, pk)
    form = VariantForm(request.POST)
    if not form.is_valid():
        return render(request, 'seller/products/detail.html', _context(request, product, variant_forms=form))
    variant_id = form.cleaned_data.get('variant')
    variant = get_object_or_404(ProductVariant, pk=variant_id, product=product) if variant_id else None
    return _run(request, product, lambda: services.save_variant_with_stock(
        product, actor=request.user, variant=variant, stock=form.cleaned_data['stock'], request=request,
        **form.fields_for_service()), 'Variant saved.')


@require_POST
@seller_required
def image_add_view(request, pk):
    product = _own_product(request, pk)
    form = ImageForm(request.POST, request.FILES)
    if not form.is_valid():
        return render(request, 'seller/products/detail.html', _context(request, product, image_form=form))
    data = form.cleaned_data
    return _run(request, product, lambda: catalogue.add_product_image(
        product, actor=request.user, file=data['file'], alt_text=data['alt_text'], is_primary=data['is_primary'],
        sort_order=product.images.count(), request=request), 'Photo added.')


@require_POST
@seller_required
def image_primary_view(request, pk, image_pk):
    product = _own_product(request, pk)
    image = get_object_or_404(ProductImage, pk=image_pk, product=product)
    return _run(request, product, lambda: catalogue.set_primary_image(image, actor=request.user, request=request),
                'Main photo changed.')


@require_POST
@seller_required
def image_remove_view(request, pk, image_pk):
    product = _own_product(request, pk)
    image = get_object_or_404(ProductImage, pk=image_pk, product=product)
    return _run(request, product, lambda: catalogue.remove_product_image(image, actor=request.user, request=request),
                'Photo removed.')


@require_POST
@seller_required
def product_submit_view(request, pk):
    product = _own_product(request, pk)
    return _run(request, product, lambda: catalogue.submit_product(product, actor=request.user, request=request),
                'Submitted. The Graam Factory team will review it.')


@require_POST
@seller_required
def product_publish_view(request, pk):
    product = _own_product(request, pk)
    return _run(request, product, lambda: catalogue.publish_product(product, actor=request.user, request=request),
                'Published. Your product is live.')
