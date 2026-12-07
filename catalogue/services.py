"""Business rules for categories and products.

Seller document checks read seller-app models at call time through
`apps.get_model`. The catalogue app must not import the seller app, so the
import graph stays acyclic (seller depends on catalogue, not the reverse).
"""
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify

from accounts.models import SellerProfile
from accounts.permissions import ADMIN, SUPER_ADMIN, is_master_user
from audit.services import log_action

from . import constants as c
from .claims import CLAIMS
from .validators import MAX_IMAGES_PER_PRODUCT, validate_product_image
from .models import Category, CategoryDocumentRequirement, DocumentType, Product, ProductImage, ProductVariant

PRODUCT_SELLER = 'SELLER'
PRODUCT_STAFF = 'STAFF'
PRODUCT_SYSTEM = 'SYSTEM'

# (from, to) -> the roles that may drive the move. Anything not listed is refused.
# A move is allowed when the actor matches any listed role.
PRODUCT_TRANSITIONS = {
    (c.PRODUCT_DRAFT, c.PRODUCT_SUBMITTED): {PRODUCT_SELLER},
    (c.PRODUCT_NEEDS_CHANGES, c.PRODUCT_SUBMITTED): {PRODUCT_SELLER},
    (c.PRODUCT_SUBMITTED, c.PRODUCT_APPROVED): {PRODUCT_STAFF},
    (c.PRODUCT_SUBMITTED, c.PRODUCT_NEEDS_CHANGES): {PRODUCT_STAFF},
    (c.PRODUCT_SUBMITTED, c.PRODUCT_REJECTED): {PRODUCT_STAFF},
    (c.PRODUCT_APPROVED, c.PRODUCT_LIVE): {PRODUCT_SELLER},
    # The seller takes a product back from review to change it (withdraw_product), then submits it again.
    (c.PRODUCT_SUBMITTED, c.PRODUCT_DRAFT): {PRODUCT_SELLER},
    # Content edits send a product back for verification before it can be seen.
    (c.PRODUCT_APPROVED, c.PRODUCT_SUBMITTED): {PRODUCT_SELLER},
    (c.PRODUCT_LIVE, c.PRODUCT_SUBMITTED): {PRODUCT_SELLER},
    (c.PRODUCT_PAUSED, c.PRODUCT_SUBMITTED): {PRODUCT_SELLER},
    # Admin stops and activates a product. Expiry or suspension pauses it automatically.
    (c.PRODUCT_LIVE, c.PRODUCT_PAUSED): {PRODUCT_STAFF, PRODUCT_SYSTEM, PRODUCT_SELLER},
    # A seller may switch their own product off and on again (see disable_product and enable_product). Only the team can
    # turn on a product that the team or the system stopped.
    (c.PRODUCT_PAUSED, c.PRODUCT_LIVE): {PRODUCT_STAFF, PRODUCT_SELLER},
}

# Content can only be edited in these states. Edits in the other states are refused.
EDITABLE_WITHOUT_RESUBMIT = {c.PRODUCT_DRAFT, c.PRODUCT_NEEDS_CHANGES}
EDITABLE_WITH_RESUBMIT = {c.PRODUCT_APPROVED, c.PRODUCT_LIVE, c.PRODUCT_PAUSED}

MODERATION_STAFF_ROLES = (ADMIN, SUPER_ADMIN)


class InvalidProductTransition(ValidationError):
    """Raised when a product status move is not in PRODUCT_TRANSITIONS."""


def _seller_models():
    SellerCategory = apps.get_model('seller', 'SellerCategory')
    SellerDocument = apps.get_model('seller', 'SellerDocument')
    return SellerCategory, SellerDocument


def validate_category_depth(category):
    """Categories nest at most two levels: a category and its sub-category."""
    parent = category.parent
    if parent is None:
        return
    if category.pk is not None and parent.pk == category.pk:
        raise ValidationError('A category cannot be its own parent.')
    if parent.parent_id is not None:
        raise ValidationError(f'Categories nest at most {c.MAX_CATEGORY_DEPTH} levels deep.')
    if category.pk is not None and category.children.exists():
        raise ValidationError('A category that has sub-categories cannot become a sub-category.')


def _has_current_approved_document(seller, document_type, seller_category=None):
    """True if the seller holds a current, APPROVED, unexpired document of this type.

    With `seller_category`, a category-specific document or a whole-seller
    document (seller_category null) counts. Without it, only whole-seller ones do.
    """
    _SellerCategory, SellerDocument = _seller_models()
    documents = SellerDocument.objects.filter(
        seller=seller,
        document_type=document_type,
        is_current=True,
        status='APPROVED',
    ).filter(Q(expires_on__isnull=True) | Q(expires_on__gte=timezone.localdate()))
    if seller_category is not None:
        documents = documents.filter(Q(seller_category=seller_category) | Q(seller_category__isnull=True))
    else:
        documents = documents.filter(seller_category__isnull=True)
    return documents.exists()


def document_state(seller, document_type, seller_category=None):
    """Why a required document does not count yet: 'none', 'waiting' (uploaded, not approved), 'rejected' or 'expired'."""
    _SellerCategory, SellerDocument = _seller_models()
    documents = SellerDocument.objects.filter(seller=seller, document_type=document_type, is_current=True)
    if seller_category is not None:
        documents = documents.filter(Q(seller_category=seller_category) | Q(seller_category__isnull=True))
    else:
        documents = documents.filter(seller_category__isnull=True)
    document = documents.order_by('-uploaded_at', '-pk').first()
    if document is None:
        return 'none'
    return {'UPLOADED': 'waiting', 'UNDER_REVIEW': 'waiting', 'REJECTED': 'rejected'}.get(document.status, 'expired')


DOCUMENT_STATE_TEXT = {
    'none': 'not uploaded yet.',
    'waiting': 'uploaded. It is waiting for the Graam Factory team to approve it.',
    'rejected': 'the team turned it down. Upload it again.',
    'expired': 'it has expired. Upload a new one.',
}


def missing_documents(seller, category):
    """Mandatory category requirements (after applies_when) with no qualifying document."""
    SellerCategory, _SellerDocument = _seller_models()
    seller_category = SellerCategory.objects.filter(seller=seller, category=category).first()
    missing = []
    requirements = CategoryDocumentRequirement.objects.filter(
        category=category, is_mandatory=True
    ).select_related('document_type')
    for requirement in requirements:
        if not requirement.applies_to(seller):
            continue
        if not _has_current_approved_document(seller, requirement.document_type, seller_category):
            missing.append(requirement)
    return missing


def missing_claim_documents(seller, claims):
    """Claims whose required seller document is missing, expired or not approved."""
    missing = []
    for claim in claims:
        if claim not in CLAIMS:
            missing.append(claim)
            continue
        code = CLAIMS[claim]
        if code is None:
            continue
        document_type = DocumentType.objects.filter(code=code).first()
        if document_type is None or not _has_current_approved_document(seller, document_type):
            missing.append(claim)
    return missing


def _driver_allows(product, driver, actor, system):
    if driver == PRODUCT_SYSTEM:
        # Only internal callers (suspension, expiry) can use the SYSTEM driver.
        return system
    if driver == PRODUCT_STAFF:
        return actor is not None and actor.staff_role in MODERATION_STAFF_ROLES
    return actor is not None and actor.pk == product.seller.user_id


def _check_driver(product, drivers, actor, system=False):
    if not any(_driver_allows(product, driver, actor, system) for driver in drivers):
        raise PermissionDenied('You are not allowed to make this product transition.')


def _change_product_status(product, to_status, *, actor, note='', request=None,
                           precondition=None, extra=None, system=False):
    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=product.pk)
        from_status = product.status

        driver = PRODUCT_TRANSITIONS.get((from_status, to_status))
        if driver is None:
            raise InvalidProductTransition(f'Cannot move product from {from_status} to {to_status}.')
        _check_driver(product, driver, actor, system=system)
        if precondition is not None:
            precondition(product)

        product.status = to_status
        for field, value in (extra or {}).items():
            setattr(product, field, value)
        product.save()

        log_action(
            actor=actor,
            action='PRODUCT_STATUS_CHANGED',
            target=product,
            before={'status': from_status},
            after={'status': to_status},
            note=note,
            request=request,
        )
        return product


def _unique_slug(seller, title):
    base = slugify(title)[:200] or 'product'
    candidate = base
    counter = 2
    while Product.objects.filter(seller=seller, slug=candidate).exists():
        candidate = f'{base[:200]}-{counter}'
        counter += 1
    return candidate


PRODUCT_CREATE_FIELDS = {
    'title', 'story', 'origin_village', 'origin_district', 'origin_state',
    'origin_pincode', 'description', 'attributes', 'claims', 'regulatory_details',
}


def create_product(seller, category, *, actor, request=None, **fields):
    """Create a DRAFT product. Refused unless the seller and the category are both APPROVED."""
    SellerCategory, _SellerDocument = _seller_models()

    if actor is None or actor.pk != seller.user_id:
        raise PermissionDenied('Only the seller can create products.')
    if not category_is_visible(category):
        raise ValidationError('This category is hidden and cannot take new products.')
    # A seller who is still being approved can fill in drafts. Publishing is what needs approval.
    if seller.approval_status in (SellerProfile.APPROVAL_REJECTED, SellerProfile.APPROVAL_SUSPENDED):
        raise ValidationError('This seller account cannot add products right now.')
    seller_category = SellerCategory.objects.filter(seller=seller, category=category).first()
    if seller_category is None or seller_category.status in ('REJECTED', 'SUSPENDED'):
        raise ValidationError('Apply for this category before adding products to it.')

    unexpected = set(fields) - PRODUCT_CREATE_FIELDS
    if unexpected:
        raise ValidationError(f'Unsupported product fields: {sorted(unexpected)}.')

    with transaction.atomic():
        product = Product(
            seller=seller,
            category=category,
            slug=_unique_slug(seller, fields.get('title', '')),
            **fields,
        )
        product.full_clean()
        product.save()
        log_action(
            actor=actor,
            action='PRODUCT_CREATED',
            target=product,
            after={'status': product.status, 'title': product.title},
            request=request,
        )
        return product


def submit_problems(product):
    """What is still missing before this product can be sent for review, as [(key, message)].

    Keys: documents, claims, licence, variants, images. The seller's review page links each one to the right step."""
    problems = []
    seller_category = _seller_models()[0].objects.filter(seller=product.seller, category=product.category).first()
    for requirement in missing_documents(product.seller, product.category):
        state = document_state(product.seller, requirement.document_type, seller_category)
        problems.append(('documents', f'{requirement.document_type.label}: {DOCUMENT_STATE_TEXT[state]}'))
    bad_claims = missing_claim_documents(product.seller, product.claims)
    if bad_claims:
        problems.append(('claims', f'Claims without a valid supporting document: {", ".join(bad_claims)}.'))
    if is_regulated(product) and not (product.regulatory_details or '').strip():
        problems.append(('licence', 'Add the licence or label details. This product is in a regulated category or makes claims.'))
    if not product.variants.exists():
        problems.append(('variants', 'Add at least one variant.'))
    images = product.images.all()
    if not images.exists():
        problems.append(('images', 'Add at least one image.'))
    elif images.filter(is_primary=True).count() != 1:
        problems.append(('images', 'Mark exactly one image as primary.'))
    return problems


def _assert_ready_to_submit(product):
    problems = [message for _key, message in submit_problems(product)]
    if problems:
        raise ValidationError(problems)


def _assert_submit_state(product):
    if product.status not in (c.PRODUCT_DRAFT, c.PRODUCT_NEEDS_CHANGES):
        raise InvalidProductTransition(
            f'Only a draft or a product needing changes can be submitted (it is {product.status}).'
        )


def submit_product(product, *, actor, request=None):
    def precondition(current):
        _assert_submit_state(current)
        _assert_ready_to_submit(current)

    return _change_product_status(
        product,
        c.PRODUCT_SUBMITTED,
        actor=actor,
        request=request,
        precondition=precondition,
    )


def _assert_publishable(product):
    SellerCategory, _SellerDocument = _seller_models()
    if product.seller.approval_status != SellerProfile.APPROVAL_APPROVED:
        raise ValidationError('The seller is not approved.')
    seller_category = SellerCategory.objects.filter(
        seller=product.seller, category=product.category
    ).first()
    if seller_category is None or seller_category.status != 'APPROVED':
        raise ValidationError('The seller is not approved for this category.')
    if not category_is_visible(product.category):
        raise ValidationError('This category is hidden, so the product cannot be made visible.')


def publish_product(product, *, actor, request=None):
    return _change_product_status(
        product,
        c.PRODUCT_LIVE,
        actor=actor,
        request=request,
        precondition=_assert_publishable,
        extra={'live_at': timezone.now()},
    )


def pause_products_for(seller=None, seller_category=None, *, actor, reason, request=None):
    """Pause LIVE products for a whole seller, or for one seller-category. One audit row each."""
    if seller_category is not None:
        queryset = Product.objects.filter(
            seller=seller_category.seller,
            category=seller_category.category,
            status=c.PRODUCT_LIVE,
        )
    elif seller is not None:
        queryset = Product.objects.filter(seller=seller, status=c.PRODUCT_LIVE)
    else:
        raise ValueError('Pass either seller or seller_category.')

    paused = []
    with transaction.atomic():
        for product in queryset:
            paused.append(
                _change_product_status(
                    product,
                    c.PRODUCT_PAUSED,
                    actor=actor,
                    note=reason,
                    request=request,
                    system=True,
                )
            )
    return paused


def pause_non_compliant_products(seller, *, actor, reason, request=None):
    """Pause LIVE products whose category or claim documents are no longer satisfied."""
    paused = []
    with transaction.atomic():
        live = Product.objects.filter(seller=seller, status=c.PRODUCT_LIVE).select_related('category')
        for product in live:
            still_ok = not missing_documents(seller, product.category) and not missing_claim_documents(
                seller, product.claims
            )
            if still_ok:
                continue
            paused.append(
                _change_product_status(
                    product,
                    c.PRODUCT_PAUSED,
                    actor=actor,
                    note=reason,
                    request=request,
                    system=True,
                )
            )
    return paused


# ---------------------------------------------------------------------------
# Seller-only content editing. Admins never edit product content.
# ---------------------------------------------------------------------------

def _edit_content(product, *, actor, request=None, summary, mutate, staff=False):
    """Apply a change to a product's content under lock.

    A seller's change is allowed in the editable states, and sends a live or approved product back for review.
    `staff=True` is the team editing any product in any state: nothing is resubmitted and the status never changes.
    `mutate(product)` performs the change and returns a value. Returns (product, value).
    """
    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=product.pk)
        if staff:
            _require_moderator(actor)
        else:
            if actor is None or actor.pk != product.seller.user_id:
                raise PermissionDenied('Only the seller can edit this product.')
            if product.status not in EDITABLE_WITHOUT_RESUBMIT | EDITABLE_WITH_RESUBMIT:
                raise ValidationError(f'A product in {product.status} cannot be edited right now.')

        value = mutate(product)
        if not staff and product.status in EDITABLE_WITH_RESUBMIT:
            product = _change_product_status(
                product,
                c.PRODUCT_SUBMITTED,
                actor=actor,
                note='Content edited; re-verification required.',
                request=request,
            )
        log_action(
            actor=actor,
            action='PRODUCT_EDITED_BY_STAFF' if staff else 'PRODUCT_UPDATED',
            target=product,
            after={'summary': summary, 'status': product.status},
            request=request,
        )
        return product, value


def update_product(product, *, actor, request=None, staff=False, **fields):
    unexpected = set(fields) - PRODUCT_CREATE_FIELDS
    if unexpected:
        raise ValidationError(f'Unsupported product fields: {sorted(unexpected)}.')

    def mutate(current):
        for field, value in fields.items():
            setattr(current, field, value)
        current.full_clean()
        current.save()

    product, _ = _edit_content(
        product, actor=actor, request=request, summary=sorted(fields), mutate=mutate, staff=staff
    )
    return product


def save_variant(product, *, actor, request=None, variant=None, staff=False, **fields):
    """Create a variant when `variant` is None, otherwise update it. Returns the variant."""
    if variant is not None and variant.product_id != product.pk:
        raise ValidationError('That variant belongs to a different product.')

    def mutate(current):
        target = variant if variant is not None else ProductVariant(product=current)
        for field, value in fields.items():
            setattr(target, field, value)
        target.full_clean()
        target.save()
        return target

    _product, saved = _edit_content(
        product, actor=actor, request=request, summary=['variant:' + str(fields.get('sku', ''))], mutate=mutate,
        staff=staff
    )
    return saved


def add_product_image(product, *, actor, file, alt_text, is_primary=False, sort_order=0, request=None, staff=False):
    validate_product_image(file)
    is_primary_requested = is_primary
    if not (alt_text or '').strip():
        raise ValidationError('Describe the photo in a few words (for people who cannot see it).')

    def mutate(current):
        if current.images.count() >= MAX_IMAGES_PER_PRODUCT:
            raise ValidationError(f'A product can have at most {MAX_IMAGES_PER_PRODUCT} photos.')
        # The first photo is the primary one.
        is_primary = is_primary_requested or not current.images.filter(is_primary=True).exists()
        if is_primary:
            current.images.filter(is_primary=True).update(is_primary=False)
        image = ProductImage(
            product=current,
            file=file,
            alt_text=alt_text,
            is_primary=is_primary,
            sort_order=sort_order,
        )
        image.full_clean()
        image.save()
        return image

    _product, image = _edit_content(
        product, actor=actor, request=request, summary=['image:added'], mutate=mutate, staff=staff
    )
    return image


def remove_product_image(image, *, actor, request=None, staff=False):
    """Delete a photo. If it was the primary one, the next photo becomes primary."""
    def mutate(current):
        photo = current.images.get(pk=image.pk)
        was_primary = photo.is_primary
        photo.file.delete(save=False)
        photo.delete()
        if was_primary:
            replacement = current.images.order_by('sort_order', 'pk').first()
            if replacement is not None:
                replacement.is_primary = True
                replacement.save(update_fields=['is_primary'])
        return None

    _product, _ = _edit_content(
        image.product, actor=actor, request=request, summary=['image:removed'], mutate=mutate, staff=staff
    )


def set_primary_image(image, *, actor, request=None, staff=False):
    def mutate(current):
        current.images.filter(is_primary=True).exclude(pk=image.pk).update(is_primary=False)
        image.is_primary = True
        image.save()
        return image

    _product, updated = _edit_content(
        image.product, actor=actor, request=request, summary=['image:primary'], mutate=mutate, staff=staff
    )
    return updated


# ---------------------------------------------------------------------------
# Admin visibility controls. Admins activate or stop a product; they never edit it.
# ---------------------------------------------------------------------------

def _assert_activatable(product):
    _assert_publishable(product)
    problems = []
    missing = missing_documents(product.seller, product.category)
    if missing:
        problems.append('Missing required documents: ' + ', '.join(req.document_type.code for req in missing) + '.')
    bad_claims = missing_claim_documents(product.seller, product.claims)
    if bad_claims:
        problems.append('Claims without a valid supporting document: ' + ', '.join(bad_claims) + '.')
    if problems:
        raise ValidationError(problems)


def staff_set_category(product, category, *, actor, request=None):
    """Team: put a product in another category, in any status. Unlike the review-time change, this does not need the
    product to be submitted or the seller to be approved for the category."""
    _require_moderator(actor)
    if not category_is_visible(category):
        raise ValidationError('That category is hidden.')
    with transaction.atomic():
        product = Product.objects.select_for_update().select_related('category').get(pk=product.pk)
        if category.pk == product.category_id:
            return product
        before = product.category
        product.category = category
        product.save(update_fields=['category', 'updated_at'])
        log_action(actor=actor, action='PRODUCT_CATEGORY_CHANGED', target=product, before={'category': before.name},
                   after={'category': category.name}, note='Changed by the team while editing.', request=request)
    return product


def withdraw_product(product, *, actor, request=None):
    """Seller: take a product back from review, to change it. It becomes a draft and is submitted again when ready."""
    _require_owner(product, actor)
    return _change_product_status(product, c.PRODUCT_DRAFT, actor=actor, note='Withdrawn by the seller to edit.',
                                  request=request)


def _require_moderator(actor):
    """The team-only moves share transitions with the seller's own switch, so they must check who is calling."""
    if actor is None or actor.staff_role not in MODERATION_STAFF_ROLES:
        raise PermissionDenied('Only the Graam Factory team can do this.')


def activate_product(product, *, actor, request=None):
    """Staff: PAUSED back to LIVE (Active). Refused until the seller's documents are valid again."""
    _require_moderator(actor)
    return _change_product_status(
        product,
        c.PRODUCT_LIVE,
        actor=actor,
        request=request,
        precondition=_assert_activatable,
        extra={'live_at': timezone.now()},
    )


def paused_by_seller(product):
    """True if the last move to PAUSED was the seller switching it off, not the team or an expiry."""
    from audit.models import AuditLog
    row = (AuditLog.objects.filter(target_app_label='catalogue', target_model='product', target_id=str(product.pk),
                                   action='PRODUCT_STATUS_CHANGED', after__status=c.PRODUCT_PAUSED)
           .order_by('-created_at', '-pk').first())
    return bool(row and row.actor_id is not None and row.actor_id == product.seller.user_id)


def _require_owner(product, actor):
    if actor is None or actor.pk != product.seller.user_id:
        raise PermissionDenied('Only the seller can switch their own product on or off.')


def disable_product(product, *, actor, request=None):
    """Seller: switch a live product off. Shoppers stop seeing it. It can be switched on again."""
    _require_owner(product, actor)
    return _change_product_status(product, c.PRODUCT_PAUSED, actor=actor, note='Switched off by the seller.',
                                  request=request)


def _assert_seller_can_enable(product):
    if not paused_by_seller(product):
        raise ValidationError('The Graam Factory team stopped this product, so only the team can turn it back on.')
    _assert_activatable(product)


def enable_product(product, *, actor, request=None):
    """Seller: switch a product they switched off back on. Refused if the team stopped it, or documents are no longer valid."""
    _require_owner(product, actor)
    return _change_product_status(product, c.PRODUCT_LIVE, actor=actor, note='Switched on by the seller.',
                                  request=request, precondition=_assert_seller_can_enable,
                                  extra={'live_at': timezone.now()})


def stop_product(product, *, actor, reason, request=None):
    """Staff: LIVE to PAUSED. A reason is required so the seller knows why."""
    _require_moderator(actor)
    if not reason or not reason.strip():
        raise ValidationError('A reason is required to stop a product.')
    return _change_product_status(
        product,
        c.PRODUCT_PAUSED,
        actor=actor,
        note=reason,
        request=request,
    )



# --- categories (master only) -----------------------------------------------------------------------------

def _require_master(actor):
    if actor is None or not is_master_user(actor):
        raise PermissionDenied('Only the master dashboard can do this.')


def category_is_visible(category):
    """A category is visible when it and its parent are not hidden. Reads the current rows, not the caller's copy."""
    fresh = Category.objects.select_related('parent').get(pk=category.pk)
    return fresh.is_active and (fresh.parent_id is None or fresh.parent.is_active)


def category_family(category):
    """The category and its sub-categories."""
    return [category.pk, *category.children.values_list('pk', flat=True)] if category.pk else []


def live_product_count(category):
    """Active (LIVE) products in this category or any sub-category."""
    return Product.objects.filter(category_id__in=category_family(category), status=c.PRODUCT_LIVE).count()


def product_count(category):
    return Product.objects.filter(category_id__in=category_family(category)).count()


def _category_snapshot(category):
    return {'name': category.name, 'slug': category.slug, 'parent': category.parent.name if category.parent else None,
            'is_active': category.is_active, 'sort_order': category.sort_order, 'risk_tier': category.risk_tier}


def _clean_name(name):
    name = (name or '').strip()
    if not name:
        raise ValidationError('Give the category a name.')
    if len(name) > 120:
        raise ValidationError('The name can be at most 120 characters.')
    return name


def _slug_for(name, explicit, *, exclude_pk=None):
    """An explicit slug must be free. A slug made from the name gets -2, -3 ... until it is."""
    taken = Category.objects.exclude(pk=exclude_pk) if exclude_pk else Category.objects.all()
    if explicit:
        slug = slugify(explicit)[:140]
        if not slug:
            raise ValidationError('That slug has no usable characters.')
        if taken.filter(slug=slug).exists():
            raise ValidationError(f'The slug "{slug}" is already used by another category.')
        return slug
    base = slugify(name)[:130] or 'category'
    slug, counter = base, 2
    while taken.filter(slug=slug).exists():
        slug = f'{base}-{counter}'
        counter += 1
    return slug


def _next_sort_order(parent):
    last = Category.objects.filter(parent=parent).order_by('-sort_order').first()
    return (last.sort_order + 10) if last else 10


def create_category(*, actor, name, parent=None, slug='', risk_tier=Category.RISK_LOW, request=None):
    _require_master(actor)
    name = _clean_name(name)
    if risk_tier not in dict(Category.RISK_CHOICES):
        raise ValidationError('Choose a risk tier.')
    with transaction.atomic():
        category = Category(name=name, slug=_slug_for(name, slug), parent=parent, risk_tier=risk_tier,
                            sort_order=_next_sort_order(parent))
        category.full_clean()
        category.save()
        log_action(actor=actor, action='CATEGORY_CREATED', target=category, after=_category_snapshot(category),
                   request=request)
    return category


def rename_category(category, *, actor, name, slug=None, request=None):
    """Rename. The slug only changes when asked, and never once the category or a sub-category has products."""
    _require_master(actor)
    name = _clean_name(name)
    with transaction.atomic():
        category = Category.objects.select_for_update().get(pk=category.pk)
        before = _category_snapshot(category)
        new_slug = category.slug
        if slug and slugify(slug) != category.slug:
            if product_count(category):
                raise ValidationError('The slug is fixed once the category has products, because links depend on it.')
            new_slug = _slug_for(name, slug, exclude_pk=category.pk)
        if name == category.name and new_slug == category.slug:
            return category
        category.name, category.slug = name, new_slug
        category.save(update_fields=['name', 'slug'])
        log_action(actor=actor, action='CATEGORY_RENAMED', target=category, before=before,
                   after=_category_snapshot(category), request=request)
    return category


def move_category(category, *, actor, parent, request=None):
    """Move under `parent`, or to the top level with parent None. No cycles, at most two levels."""
    _require_master(actor)
    with transaction.atomic():
        category = Category.objects.select_for_update().get(pk=category.pk)
        if parent is not None:
            parent = Category.objects.get(pk=parent.pk)
            if parent.pk == category.pk or category.pk in _ancestor_ids(parent):
                raise ValidationError('A category cannot be moved under itself or one of its own sub-categories.')
        if category.parent_id == (parent.pk if parent else None):
            return category
        before = _category_snapshot(category)
        category.parent = parent
        category.sort_order = _next_sort_order(parent)
        category.full_clean()
        category.save(update_fields=['parent', 'sort_order'])
        log_action(actor=actor, action='CATEGORY_MOVED', target=category, before=before,
                   after=_category_snapshot(category), request=request)
    return category


def _ancestor_ids(category):
    ids, node = [], category
    while node is not None and node.pk not in ids:
        ids.append(node.pk)
        node = node.parent
    return ids


def reorder_category(category, *, actor, direction, request=None):
    """Move one place up or down among its siblings. Sort orders are renumbered 10, 20, 30 first."""
    _require_master(actor)
    if direction not in ('up', 'down'):
        raise ValidationError('Choose up or down.')
    with transaction.atomic():
        category = Category.objects.select_for_update().get(pk=category.pk)
        siblings = list(Category.objects.select_for_update().filter(parent_id=category.parent_id)
                        .order_by('sort_order', 'name', 'pk'))
        index = next(i for i, sibling in enumerate(siblings) if sibling.pk == category.pk)
        target = index - 1 if direction == 'up' else index + 1
        if target < 0 or target >= len(siblings):
            raise ValidationError('It is already at the ' + ('top' if direction == 'up' else 'bottom') + '.')
        siblings[index], siblings[target] = siblings[target], siblings[index]
        before = {'sort_order': category.sort_order}
        for position, sibling in enumerate(siblings, start=1):
            if sibling.sort_order != position * 10:
                sibling.sort_order = position * 10
                sibling.save(update_fields=['sort_order'])
        category.refresh_from_db()
        log_action(actor=actor, action='CATEGORY_REORDERED', target=category, before=before,
                   after={'sort_order': category.sort_order, 'direction': direction}, request=request)
    return category


def set_category_visibility(category, *, actor, visible, request=None):
    """Hide or show. A category with active (LIVE) products, here or below, cannot be hidden."""
    _require_master(actor)
    with transaction.atomic():
        category = Category.objects.select_for_update().get(pk=category.pk)
        if category.is_active == visible:
            return category
        if not visible:
            live = live_product_count(category)
            if live:
                raise ValidationError(
                    f'{live} active product(s) are in this category. Move them to another category first.')
        before = _category_snapshot(category)
        category.is_active = visible
        category.save(update_fields=['is_active'])
        log_action(actor=actor, action='CATEGORY_SHOWN' if visible else 'CATEGORY_HIDDEN', target=category,
                   before=before, after=_category_snapshot(category), request=request)
    return category


def delete_category(category, *, actor, request=None):
    """Delete an empty category. Refused with active products, any products, sub-categories or approved sellers."""
    _require_master(actor)
    SellerCategory, _SellerDocument = _seller_models()
    with transaction.atomic():
        category = Category.objects.select_for_update().get(pk=category.pk)
        live = live_product_count(category)
        if live:
            raise ValidationError(
                f'{live} active product(s) are in this category. Move them to another category first.')
        if product_count(category):
            raise ValidationError('This category has products. Move them to another category first.')
        if category.children.exists():
            raise ValidationError('This category has sub-categories. Move or delete them first.')
        if SellerCategory.objects.filter(category=category).exists():
            raise ValidationError('Sellers have applied for this category. Hide it instead of deleting it.')
        requirements = category.requirements.count()
        snapshot = _category_snapshot(category)
        log_action(actor=actor, action='CATEGORY_DELETED', target=category, before=snapshot,
                   note=f'{requirements} document requirement(s) removed with it.', request=request)
        category.delete()


def change_product_category(product, category, *, actor, request=None):
    """Master, while reviewing: put a submitted product in a better category. The seller must be approved for it."""
    _require_master(actor)
    SellerCategory, _SellerDocument = _seller_models()
    with transaction.atomic():
        product = Product.objects.select_for_update().select_related('seller', 'category').get(pk=product.pk)
        if product.status != c.PRODUCT_SUBMITTED:
            raise ValidationError('The category can only be changed while a product is waiting for review.')
        if category.pk == product.category_id:
            return product
        if not category_is_visible(category):
            raise ValidationError('That category is hidden.')
        approved = SellerCategory.objects.filter(seller=product.seller, category=category, status='APPROVED').exists()
        if not approved:
            raise ValidationError(
                'The seller is not approved for that category. Approve them for it first, or choose another.')
        before = product.category
        product.category = category
        product.save(update_fields=['category', 'updated_at'])
        log_action(actor=actor, action='PRODUCT_CATEGORY_CHANGED', target=product,
                   before={'category': before.name}, after={'category': category.name}, request=request)
    return product


# --- product qualification (master only) --------------------------------------------------------------------

CHECKLIST = [
    ('photos', 'The photos are genuine and clear'),
    ('title_description', 'The title and description are accurate'),
    ('category', 'The category is correct'),
    ('price', 'The price is sensible'),
    ('origin_story', 'The maker story or origin is present'),
    ('seller_documents', "The seller's documents are approved"),
    ('licence_details', 'Licence or label details are present (food, cosmetics and other regulated items)'),
]
CHECKLIST_LABELS = dict(CHECKLIST)

REJECTION_CODES = [
    ('PROHIBITED', 'Prohibited or unsafe item'),
    ('NOT_GENUINE', 'Photos or details are not genuine'),
    ('MISSING_COMPLIANCE', 'Missing licence or compliance details'),
    ('DUPLICATE', 'Duplicate listing'),
    ('QUALITY', 'Quality is below our standard'),
    ('OTHER', 'Another reason (explain in the note)'),
]

REVIEW_DECISIONS = {'approve': c.PRODUCT_APPROVED, 'needs_changes': c.PRODUCT_NEEDS_CHANGES,
                    'reject': c.PRODUCT_REJECTED}


def is_regulated(product):
    """Licence or label details are required above LOW risk, or when the seller makes claims."""
    return product.category.risk_tier != product.category.RISK_LOW or bool(product.claims)


def required_checklist_keys(product):
    keys = [key for key, _label in CHECKLIST if key != 'licence_details']
    if is_regulated(product):
        keys.append('licence_details')
    return keys


def review_product(product, *, actor, decision, checklist, reason='', reason_code='', request=None):
    """The master's decision on a submitted product, with the checklist behind it.

    Approve: every required item ticked, and the seller's documents really in order. Send back: a reason.
    Reject: a reason code and a note. The checklist, reason and reviewer are stored on the product and in the
    audit log. Activation (and the seller's publish step) stay separate.
    """
    _require_master(actor)
    if decision not in REVIEW_DECISIONS:
        raise ValidationError('Choose approve, send back, or reject.')
    ticked = {key: bool(checklist.get(key)) for key, _label in CHECKLIST}
    reason, reason_code = (reason or '').strip(), (reason_code or '').strip()
    with transaction.atomic():
        product = Product.objects.select_for_update().select_related('seller', 'category').get(pk=product.pk)
        if product.status != c.PRODUCT_SUBMITTED:
            raise InvalidProductTransition(f'Only a submitted product can be reviewed (it is {product.status}).')
        required = required_checklist_keys(product)
        if decision == 'approve':
            if is_regulated(product) and not (product.regulatory_details or '').strip():
                raise ValidationError('This product is regulated but has no licence or label details. '
                                      'Send it back so the seller can add them.')
            unticked = [CHECKLIST_LABELS[key] for key in required if not ticked[key]]
            if unticked:
                raise ValidationError('Tick every required check before approving: ' + '; '.join(unticked) + '.')
            problems = []
            missing = missing_documents(product.seller, product.category)
            if missing:
                problems.append('Seller documents missing: ' + ', '.join(r.document_type.code for r in missing) + '.')
            bad_claims = missing_claim_documents(product.seller, product.claims)
            if bad_claims:
                problems.append('Claims without a valid document: ' + ', '.join(bad_claims) + '.')
            if problems:
                raise ValidationError(problems)
        elif decision == 'needs_changes':
            if not reason:
                raise ValidationError('Tell the seller what to change.')
        else:
            if reason_code not in dict(REJECTION_CODES):
                raise ValidationError('Choose a rejection reason.')
            if not reason:
                raise ValidationError('Add a note explaining the rejection.')
        now = timezone.now()
        record = {'items': ticked, 'required': required, 'decision': decision, 'reviewed_by': actor.email,
                  'reviewed_at': now.isoformat()}
        text_for_seller = reason if decision != 'approve' else ''
        product = _change_product_status(
            product, REVIEW_DECISIONS[decision], actor=actor, note=reason, request=request,
            extra={'moderated_by': actor, 'moderated_at': now, 'rejection_reason': text_for_seller,
                   'rejection_code': reason_code if decision == 'reject' else '', 'review_checklist': record})
        log_action(actor=actor, action='PRODUCT_REVIEWED', target=product,
                   after={'decision': decision, 'checklist': ticked, 'required': required,
                          'reason_code': reason_code if decision == 'reject' else ''},
                   note=reason, request=request)
    return product
