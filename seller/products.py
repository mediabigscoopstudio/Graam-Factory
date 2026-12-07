"""The seller's product screens. Every action calls catalogue.services or seller.services; no rule lives here."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponseNotAllowed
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
from .forms import ImageForm, ProductBasicsForm, ProductDetailsForm, VariantForm
from .models import Stock


def _text(error):
    return ' '.join(error.messages) if isinstance(error, ValidationError) else str(error)


def _own_product(request, pk):
    """A product of this seller, or a 404. Another seller's product looks like a product that does not exist."""
    return get_object_or_404(Product.objects.select_related('category__parent'), pk=pk, seller=request.seller)


def _detail(product):
    return redirect(reverse('product_detail', args=[product.pk]))


STEP_NAMES = {1: 'Basics', 2: 'Details', 3: 'Variants & pricing', 4: 'Photos', 5: 'Review & submit'}
STEP_LAST = 5


def _step_url(product, step):
    return reverse('product_step', args=[product.pk, step])


def _back_to(product, step):
    return redirect(_step_url(product, step))


def _run(request, product, operation, success, step=None):
    """Run one service call, tell the seller what happened, and return them to the step they were on."""
    try:
        operation()
        messages.success(request, success)
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _back_to(product, step) if step else _detail(product)


def _is_editable(product):
    return product.status in catalogue.EDITABLE_WITHOUT_RESUBMIT | catalogue.EDITABLE_WITH_RESUBMIT


def _complete(product):
    """Which of steps 1 to 4 are finished. Step 5 is the review."""
    images = product.images.all()
    return {
        1: True,
        2: not catalogue.is_regulated(product) or bool((product.regulatory_details or '').strip()),
        3: product.variants.exists(),
        4: images.exists() and images.filter(is_primary=True).count() == 1,
    }


def _furthest(product):
    """The first unfinished step: a draft cannot skip past it."""
    done = _complete(product)
    return next((n for n in (1, 2, 3, 4) if not done[n]), STEP_LAST)


def _open_up_to(product):
    """The last step this product may open. A draft goes step by step; a live or approved product may open any."""
    return STEP_LAST if product.status in catalogue.EDITABLE_WITH_RESUBMIT else _furthest(product)


def _stepper(product, current):
    top = _open_up_to(product) if product else 1
    done = _complete(product) if product else {}
    return [{'n': n, 'name': name, 'current': n == current, 'done': bool(done.get(n)) and n != current and n <= top,
             'url': _step_url(product, n) if product and n <= top else None} for n, name in STEP_NAMES.items()]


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


REVIEW_STEP_FOR = {'licence': 2, 'variants': 3, 'images': 4}
REVIEW_DOCS = {'documents', 'claims'}           # fixed on the Documents page, not in a product step


def _render_step(request, product, step, *, status=200, **extra):
    """One page of the add or edit wizard. `product` is None only for step 1 of a new product."""
    seller = request.seller
    context = {
        'page_title': product.title if product else 'Add a product', 'active_nav': 'products', 'product': product,
        'step': step, 'step_name': STEP_NAMES[step], 'step_count': STEP_LAST, 'steps': _stepper(product, step),
        'resubmits': bool(product) and product.status in catalogue.EDITABLE_WITH_RESUBMIT,
        'has_pickup': seller.ship_from_addresses.filter(is_default=True, is_active=True).exists(),
    }
    if product and step == 1:
        context['form'] = ProductBasicsForm(initial={f: getattr(product, f) for f in (
            'title', 'origin_village', 'origin_district', 'origin_state', 'origin_pincode')}, with_category=False)
    if not product:
        categories = selectors.product_categories(seller)
        context.update(form=ProductBasicsForm(categories=categories), has_categories=categories.exists())
    if product and step == 2:
        context['form'] = ProductDetailsForm(initial={f: getattr(product, f) for f in (
            'description', 'story', 'claims', 'regulatory_details')})
        context['regulated'] = catalogue.is_regulated(product)
    if product and step == 3:
        context.update(variants=_variant_rows(product), new_variant_form=VariantForm(), can_continue=product.variants.exists())
    if product and step == 4:
        context.update(images=product.images.order_by('sort_order', 'pk'), image_form=ImageForm(),
                       can_continue=_complete(product)[4])
    if product and step == 5:
        problems = catalogue.submit_problems(product)
        context.update(
            problems=[{'message': m, 'url': reverse('seller_documents') if k in REVIEW_DOCS
                       else (_step_url(product, REVIEW_STEP_FOR[k]) if k in REVIEW_STEP_FOR else '')} for k, m in problems],
            ready=not problems,
            variants=_variant_rows(product), images=product.images.order_by('sort_order', 'pk'),
            regulated=catalogue.is_regulated(product), can_submit=product.status in (c.PRODUCT_DRAFT, c.PRODUCT_NEEDS_CHANGES))
    context.update(extra)
    return render(request, f'seller/products/step{step}.html', context, status=status)


LOW_STOCK = 5


def _list_rows(seller):
    """One row per product with its variants and stock, and the actions the seller may take, in a few queries."""
    products = list(selectors.seller_products(seller).prefetch_related('variants', 'images'))
    stock = {}
    for s in Stock.objects.filter(variant__product__in=products):
        stock[s.variant_id] = stock.get(s.variant_id, 0) + s.quantity_on_hand
    rows = []
    for product in products:
        variants = [{'variant': v, 'stock': stock.get(v.pk, 0)} for v in sorted(product.variants.all(), key=lambda v: v.pk)]
        paused = product.status == c.PRODUCT_PAUSED
        mine = paused and catalogue.paused_by_seller(product)
        draft = product.status in (c.PRODUCT_DRAFT, c.PRODUCT_NEEDS_CHANGES)
        rows.append({
            'product': product, 'variants': variants, 'total_stock': sum(v['stock'] for v in variants),
            'photo': next((i for i in product.images.all() if i.is_primary), None) or next(iter(product.images.all()), None),
            'editable': _is_editable(product), 'next_step': _furthest(product) if draft else None,
            'can_disable': product.status == c.PRODUCT_LIVE, 'can_enable': mine, 'team_stopped': paused and not mine,
            'can_publish': product.status == c.PRODUCT_APPROVED, 'can_withdraw': product.status == c.PRODUCT_SUBMITTED,
        })
    return rows


@seller_required
def product_list_view(request):
    return render(request, 'seller/products/list.html', {
        'page_title': 'Products', 'active_nav': 'products', 'rows': _list_rows(request.seller),
        'seller_approved': request.seller.approval_status == SellerProfile.APPROVAL_APPROVED, 'low_stock': LOW_STOCK})


@seller_required
def product_create_view(request):
    """Step 1 of a new product. Saving it creates the draft, and the next steps fill it in."""
    categories = selectors.product_categories(request.seller)
    form = ProductBasicsForm(request.POST or None, categories=categories)
    if request.method == 'POST' and form.is_valid():
        try:
            product = catalogue.create_product(request.seller, form.cleaned_data['category'], actor=request.user,
                                               request=request, **form.values())
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _text(error))
        else:
            messages.success(request, 'Draft started. Now describe it.')
            return _back_to(product, 2)
    return _render_step(request, None, 1, form=form)


@seller_required
def product_step_view(request, pk, step):
    """Steps 1 to 5 of an existing product. Steps 1 and 2 save here; variants and photos save through their own URLs."""
    product = _own_product(request, pk)
    if step not in STEP_NAMES:
        raise Http404
    if not _is_editable(product):
        messages.info(request, 'This product is with the team, so it cannot be edited right now.')
        return _detail(product)
    if step > _open_up_to(product):
        return _back_to(product, _open_up_to(product))
    if request.method == 'POST':
        if step not in (1, 2):
            return HttpResponseNotAllowed(['GET'])
        return _save_step(request, product, step)
    return _render_step(request, product, step)


def _save_step(request, product, step):
    form = ProductBasicsForm(request.POST, with_category=False) if step == 1 else ProductDetailsForm(request.POST)
    if not form.is_valid():
        return _render_step(request, product, step, form=form)
    try:
        product = catalogue.update_product(product, actor=request.user, request=request, **form.values())
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
        return _render_step(request, product, step, form=form)
    messages.success(request, 'Saved.' + (' It goes back to the team for review.' if product.status == c.PRODUCT_SUBMITTED else ''))
    if request.POST.get('exit'):
        return redirect(reverse('products_list'))
    if product.status not in catalogue.EDITABLE_WITHOUT_RESUBMIT | catalogue.EDITABLE_WITH_RESUBMIT:
        return _detail(product)
    nxt = min(step + 1, _open_up_to(product))
    if nxt == step:
        messages.info(request, 'Add the licence or label details to continue. This product needs them.')
    return _back_to(product, nxt)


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


def _context(request, product):
    """The read-only overview of a product: what the team decided, what is on it, and the next action."""
    seller = request.seller
    return {
        'page_title': product.title, 'active_nav': 'products', 'product': product, 'editable': _is_editable(product),
        'resubmits': product.status in catalogue.EDITABLE_WITH_RESUBMIT, 'variants': _variant_rows(product),
        'images': product.images.order_by('sort_order', 'pk'),
        'outcome': _outcome(product), 'regulated': catalogue.is_regulated(product),
        'can_submit': product.status in (c.PRODUCT_DRAFT, c.PRODUCT_NEEDS_CHANGES),
        'continue_step': _furthest(product) if product.status in (c.PRODUCT_DRAFT, c.PRODUCT_NEEDS_CHANGES) else 1,
        'can_publish': product.status == c.PRODUCT_APPROVED,
        'can_disable': product.status == c.PRODUCT_LIVE, 'can_withdraw': product.status == c.PRODUCT_SUBMITTED,
        'can_enable': product.status == c.PRODUCT_PAUSED and catalogue.paused_by_seller(product),
        'team_stopped': product.status == c.PRODUCT_PAUSED and not catalogue.paused_by_seller(product),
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
def variant_save_view(request, pk):
    product = _own_product(request, pk)
    form = VariantForm(request.POST)
    if not form.is_valid():
        return _render_step(request, product, 3, new_variant_form=form)
    variant_id = form.cleaned_data.get('variant')
    variant = get_object_or_404(ProductVariant, pk=variant_id, product=product) if variant_id else None
    return _run(request, product, lambda: services.save_variant_with_stock(
        product, actor=request.user, variant=variant, stock=form.cleaned_data['stock'], request=request,
        **form.fields_for_service()), 'Variant saved.', step=3)


@require_POST
@seller_required
def image_add_view(request, pk):
    product = _own_product(request, pk)
    form = ImageForm(request.POST, request.FILES)
    if not form.is_valid():
        return _render_step(request, product, 4, image_form=form)
    data = form.cleaned_data
    return _run(request, product, lambda: catalogue.add_product_image(
        product, actor=request.user, file=data['file'], alt_text=data['alt_text'], is_primary=data['is_primary'],
        sort_order=product.images.count(), request=request), 'Photo added.', step=4)


@require_POST
@seller_required
def image_primary_view(request, pk, image_pk):
    product = _own_product(request, pk)
    image = get_object_or_404(ProductImage, pk=image_pk, product=product)
    return _run(request, product, lambda: catalogue.set_primary_image(image, actor=request.user, request=request),
                'Main photo changed.', step=4)


@require_POST
@seller_required
def image_remove_view(request, pk, image_pk):
    product = _own_product(request, pk)
    image = get_object_or_404(ProductImage, pk=image_pk, product=product)
    return _run(request, product, lambda: catalogue.remove_product_image(image, actor=request.user, request=request),
                'Photo removed.', step=4)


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


def _back_to_list_or_detail(request, product):
    return redirect(reverse('products_list')) if request.POST.get('from') == 'list' else _detail(product)


@require_POST
@seller_required
def product_disable_view(request, pk):
    product = _own_product(request, pk)
    try:
        catalogue.disable_product(product, actor=request.user, request=request)
        messages.success(request, f'"{product.title}" is switched off. Shoppers no longer see it.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _back_to_list_or_detail(request, product)


@require_POST
@seller_required
def product_enable_view(request, pk):
    product = _own_product(request, pk)
    try:
        catalogue.enable_product(product, actor=request.user, request=request)
        messages.success(request, f'"{product.title}" is switched on. Shoppers can see it again.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _back_to_list_or_detail(request, product)


@require_POST
@seller_required
def stock_update_view(request, pk, variant_pk):
    """Change the units on the shelf for one variant, straight from the list. Stock is not content, so it never resubmits."""
    product = _own_product(request, pk)
    variant = get_object_or_404(ProductVariant, pk=variant_pk, product=product)
    raw = (request.POST.get('stock') or '').strip()
    if not raw.isdigit():
        messages.error(request, 'Enter the number of units in stock, 0 or more.')
        return redirect(reverse('products_list'))
    try:
        services.set_variant_stock(variant, actor=request.user, quantity=int(raw), request=request)
        messages.success(request, f'Stock for {product.title} ({variant.label}) is now {int(raw)}.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return redirect(reverse('products_list'))


@require_POST
@seller_required
def product_withdraw_view(request, pk):
    """Take a submitted product back from review so it can be edited. It becomes a draft; submit it again when ready."""
    product = _own_product(request, pk)
    try:
        catalogue.withdraw_product(product, actor=request.user, request=request)
        messages.success(request, 'Taken back from review. Make your changes, then submit it again.')
        return _back_to(product, 1) if request.POST.get('from') != 'list' else redirect(reverse('products_list'))
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
        return _back_to_list_or_detail(request, product)
