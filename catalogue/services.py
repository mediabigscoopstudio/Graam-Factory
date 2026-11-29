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
from accounts.permissions import ADMIN, SUPER_ADMIN
from audit.services import log_action

from . import constants as c
from .claims import CLAIMS
from .models import CategoryDocumentRequirement, DocumentType, Product

PRODUCT_SELLER = 'SELLER'
PRODUCT_STAFF = 'STAFF'
PRODUCT_SYSTEM = 'SYSTEM'

# (from, to) -> who may drive the move. Anything not listed is refused.
PRODUCT_TRANSITIONS = {
    (c.PRODUCT_DRAFT, c.PRODUCT_SUBMITTED): PRODUCT_SELLER,
    (c.PRODUCT_NEEDS_CHANGES, c.PRODUCT_SUBMITTED): PRODUCT_SELLER,
    (c.PRODUCT_SUBMITTED, c.PRODUCT_APPROVED): PRODUCT_STAFF,
    (c.PRODUCT_SUBMITTED, c.PRODUCT_NEEDS_CHANGES): PRODUCT_STAFF,
    (c.PRODUCT_SUBMITTED, c.PRODUCT_REJECTED): PRODUCT_STAFF,
    (c.PRODUCT_APPROVED, c.PRODUCT_LIVE): PRODUCT_SELLER,
    (c.PRODUCT_LIVE, c.PRODUCT_PAUSED): PRODUCT_SYSTEM,
}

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


def _check_driver(product, driver, actor):
    if driver == PRODUCT_SYSTEM:
        return
    if driver == PRODUCT_STAFF:
        if actor is None or actor.staff_role not in MODERATION_STAFF_ROLES:
            raise PermissionDenied('Only admins can make this product transition.')
        return
    # PRODUCT_SELLER
    if actor is None or actor.pk != product.seller.user_id:
        raise PermissionDenied('Only the seller can make this product transition.')


def _change_product_status(product, to_status, *, actor, note='', request=None,
                           precondition=None, extra=None):
    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=product.pk)
        from_status = product.status

        driver = PRODUCT_TRANSITIONS.get((from_status, to_status))
        if driver is None:
            raise InvalidProductTransition(f'Cannot move product from {from_status} to {to_status}.')
        _check_driver(product, driver, actor)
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
    'origin_pincode', 'description', 'attributes', 'claims',
}


def create_product(seller, category, *, actor, request=None, **fields):
    """Create a DRAFT product. Refused unless the seller and the category are both APPROVED."""
    SellerCategory, _SellerDocument = _seller_models()

    if actor is None or actor.pk != seller.user_id:
        raise PermissionDenied('Only the seller can create products.')
    if seller.approval_status != SellerProfile.APPROVAL_APPROVED:
        raise ValidationError('The seller must be approved before creating products.')
    seller_category = SellerCategory.objects.filter(seller=seller, category=category).first()
    if seller_category is None or seller_category.status != 'APPROVED':
        raise ValidationError('The seller must be approved for this category before creating products.')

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


def _assert_ready_to_submit(product):
    problems = []
    missing = missing_documents(product.seller, product.category)
    if missing:
        names = ', '.join(req.document_type.code for req in missing)
        problems.append(f'Missing required documents: {names}.')
    bad_claims = missing_claim_documents(product.seller, product.claims)
    if bad_claims:
        problems.append(f'Claims without a valid supporting document: {", ".join(bad_claims)}.')
    if not product.variants.exists():
        problems.append('Add at least one variant.')
    images = product.images.all()
    if not images.exists():
        problems.append('Add at least one image.')
    elif images.filter(is_primary=True).count() != 1:
        problems.append('Mark exactly one image as primary.')
    if problems:
        raise ValidationError(problems)


def submit_product(product, *, actor, request=None):
    return _change_product_status(
        product,
        c.PRODUCT_SUBMITTED,
        actor=actor,
        request=request,
        precondition=_assert_ready_to_submit,
    )


MODERATION_DECISIONS = {
    c.PRODUCT_APPROVED: False,
    c.PRODUCT_NEEDS_CHANGES: True,
    c.PRODUCT_REJECTED: True,
}


def moderate_product(product, *, actor, decision, reason='', request=None):
    if decision not in MODERATION_DECISIONS:
        raise ValidationError(f'Unknown moderation decision: {decision}.')
    reason_required = MODERATION_DECISIONS[decision]
    if reason_required and not reason.strip():
        raise ValidationError('A reason is required for this decision.')

    return _change_product_status(
        product,
        decision,
        actor=actor,
        note=reason,
        request=request,
        extra={
            'moderated_by': actor,
            'moderated_at': timezone.now(),
            'rejection_reason': reason if reason_required else '',
        },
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
                )
            )
    return paused
