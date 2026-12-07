"""Seller-side business rules: documents, seller-category approval, suspension, expiry."""
import hashlib

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from accounts.models import SellerProfile
from accounts.permissions import ADMIN, SUPER_ADMIN
from accounts.services import transition_seller
from audit.services import log_action
from catalogue.constants import WHOLE_SELLER_MANDATORY
from catalogue.models import Category, CategoryDocumentRequirement, DocumentType, ProductVariant
from catalogue.services import (
    category_is_visible, missing_documents, pause_non_compliant_products, pause_products_for, save_variant,
)

from .models import SellerCategory, SellerDocument, ShipFromAddress, Stock
from .validators import sniff_content_type, validate_document_upload

STAFF_ROLES = (ADMIN, SUPER_ADMIN)

SELLER_CATEGORY_TRANSITIONS = {
    (SellerCategory.PENDING_DOCS, SellerCategory.UNDER_REVIEW),
    (SellerCategory.UNDER_REVIEW, SellerCategory.NEEDS_INFO),
    (SellerCategory.UNDER_REVIEW, SellerCategory.APPROVED),
    (SellerCategory.UNDER_REVIEW, SellerCategory.REJECTED),
    (SellerCategory.NEEDS_INFO, SellerCategory.UNDER_REVIEW),
    (SellerCategory.APPROVED, SellerCategory.SUSPENDED),
    (SellerCategory.SUSPENDED, SellerCategory.APPROVED),
    (SellerCategory.REJECTED, SellerCategory.UNDER_REVIEW),
}


CATEGORY_NOTICES = {
    SellerCategory.NEEDS_INFO: 'We need more information for your category',
    SellerCategory.APPROVED: 'Your category is approved',
    SellerCategory.REJECTED: 'Your category was not approved',
}


def _require_staff(actor):
    if actor is None or actor.staff_role not in STAFF_ROLES:
        raise PermissionDenied('Only admins can do this.')


def _require_seller(seller, actor):
    if actor is None or actor.pk != seller.user_id:
        raise PermissionDenied('Only the seller can do this.')


def _read_content_type_and_hash(file):
    head = file.read(16)
    file.seek(0)
    digest = hashlib.sha256()
    for chunk in file.chunks():
        digest.update(chunk)
    file.seek(0)
    return sniff_content_type(head), digest.hexdigest()


def upload_document(seller, document_type, file, *, actor, seller_category=None,
                    issued_on=None, expires_on=None, request=None):
    """Store a new version of a document. The previous current version is superseded."""
    _require_seller(seller, actor)
    if seller_category is not None and seller_category.seller_id != seller.pk:
        raise ValidationError('That category does not belong to this seller.')

    content_type, sha256 = _read_content_type_and_hash(file)
    if content_type is None:
        raise ValidationError('The file content does not match any allowed type.')
    validate_document_upload(
        document_type,
        content_type=content_type,
        size_bytes=file.size,
        issued_on=issued_on,
        expires_on=expires_on,
    )

    with transaction.atomic():
        previous = SellerDocument.objects.select_for_update().filter(
            seller=seller,
            document_type=document_type,
            seller_category=seller_category,
            is_current=True,
        )
        for old in previous:
            old.is_current = False
            old.status = SellerDocument.SUPERSEDED
            old.save(update_fields=['is_current', 'status'])

        document = SellerDocument(
            seller=seller,
            document_type=document_type,
            seller_category=seller_category,
            original_filename=(file.name or '')[:200],
            content_type=content_type,
            size_bytes=file.size,
            file_sha256=sha256,
            issued_on=issued_on,
            expires_on=expires_on,
            status=SellerDocument.UPLOADED,
            is_current=True,
        )
        document.file = file
        document.save()

        log_action(
            actor=actor,
            action='SELLER_DOCUMENT_UPLOADED',
            target=document,
            after={
                'document_type': document_type.code,
                'status': document.status,
                'superseded_count': len(previous),
            },
            request=request,
        )
        return document


def submit_documents(seller, *, actor, declaration_accepted, require_profile=False, request=None):
    """Seller taps approve on the declaration. Submission goes straight to UNDER_REVIEW.

    Moves DRAFT to DOCS_SUBMITTED to UNDER_REVIEW in one transaction, once the
    whole-seller mandatory documents are on file. The declaration must be accepted;
    the seller's acceptance is recorded in the audit log.
    """
    _require_seller(seller, actor)
    if not declaration_accepted:
        raise ValidationError('Please read the declaration and accept it to submit your documents.')
    if require_profile:
        incomplete = profile_gaps(seller)
        if incomplete:
            raise ValidationError('Finish your profile first: ' + ', '.join(incomplete) + '.')
    present = set(
        SellerDocument.objects.filter(
            seller=seller,
            seller_category__isnull=True,
            is_current=True,
            status__in=[
                SellerDocument.UPLOADED,
                SellerDocument.UNDER_REVIEW,
                SellerDocument.APPROVED,
            ],
        ).values_list('document_type__code', flat=True)
    )
    missing = [code for code in WHOLE_SELLER_MANDATORY if code not in present]
    if missing:
        raise ValidationError(f'Missing required documents: {", ".join(missing)}.')

    if seller.approval_status == SellerProfile.APPROVAL_NEEDS_INFO:
        return transition_seller(seller, SellerProfile.APPROVAL_UNDER_REVIEW, actor=actor,
                                 note='Seller sent the information that was asked for.', request=request)

    with transaction.atomic():
        seller = transition_seller(
            seller,
            SellerProfile.APPROVAL_DOCS_SUBMITTED,
            actor=actor,
            note='Seller accepted the declaration.',
            request=request,
        )
        return transition_seller(
            seller,
            SellerProfile.APPROVAL_UNDER_REVIEW,
            actor=actor,
            note='Submitted for review automatically.',
            request=request,
        )


def reopen_application(seller, *, actor, request=None):
    """A rejected seller starts again: REJECTED back to DRAFT. Their documents stay on file."""
    _require_seller(seller, actor)
    return transition_seller(seller, SellerProfile.APPROVAL_DRAFT, actor=actor,
                             note='Seller reopened the application.', request=request)


def start_document_review(document, *, actor, request=None):
    """Staff picks up an uploaded document: UPLOADED to UNDER_REVIEW."""
    _require_staff(actor)
    if document.status != SellerDocument.UPLOADED:
        raise ValidationError(f'Only an uploaded document can be picked up for review (it is {document.status}).')
    with transaction.atomic():
        document = SellerDocument.objects.select_for_update().get(pk=document.pk)
        before = document.status
        document.status = SellerDocument.UNDER_REVIEW
        document.save(update_fields=['status'])
        log_action(
            actor=actor,
            action='SELLER_DOCUMENT_REVIEW_STARTED',
            target=document,
            before={'status': before},
            after={'status': SellerDocument.UNDER_REVIEW},
            request=request,
        )
        return document


def review_document(document, *, actor, decision, reason='', request=None):
    _require_staff(actor)
    if document.status not in (SellerDocument.UPLOADED, SellerDocument.UNDER_REVIEW):
        raise ValidationError(f'A document in {document.status} cannot be reviewed.')
    if decision not in (SellerDocument.APPROVED, SellerDocument.REJECTED):
        raise ValidationError(f'Unknown review decision: {decision}.')
    if decision == SellerDocument.REJECTED and not reason.strip():
        raise ValidationError('A reason is required to reject a document.')

    with transaction.atomic():
        document = SellerDocument.objects.select_for_update().get(pk=document.pk)
        before = document.status
        document.status = decision
        document.reviewed_by = actor
        document.reviewed_at = timezone.now()
        document.reject_reason = reason if decision == SellerDocument.REJECTED else ''
        document.save()
        log_action(
            actor=actor,
            action='SELLER_DOCUMENT_REVIEWED',
            target=document,
            before={'status': before},
            after={'status': decision},
            note=reason,
            request=request,
        )
        if decision == SellerDocument.REJECTED:
            from accounts.notices import notify
            notify(document.seller.user, f'Please upload your {document.document_type.label} again', reason)
        return document


def set_seller_category_status(seller_category, to_status, *, actor, note='', request=None):
    _require_staff(actor)
    from_status = seller_category.status
    if (from_status, to_status) not in SELLER_CATEGORY_TRANSITIONS:
        raise ValidationError(f'Cannot move seller-category from {from_status} to {to_status}.')

    with transaction.atomic():
        seller_category = SellerCategory.objects.select_for_update().get(pk=seller_category.pk)
        if to_status == SellerCategory.APPROVED:
            missing = missing_documents(seller_category.seller, seller_category.category)
            if missing:
                names = ', '.join(req.document_type.code for req in missing)
                raise ValidationError(f'Documents are still missing for this category: {names}.')

        seller_category.status = to_status
        if to_status == SellerCategory.APPROVED:
            seller_category.approved_at = timezone.now()
            seller_category.approved_by = actor
        seller_category.save()

        if to_status == SellerCategory.SUSPENDED:
            pause_products_for(
                seller_category=seller_category,
                actor=actor,
                reason=note or 'Category suspended',
                request=request,
            )

        log_action(
            actor=actor,
            action='SELLER_CATEGORY_STATUS_CHANGED',
            target=seller_category,
            before={'status': from_status},
            after={'status': to_status},
            note=note,
            request=request,
        )
        if to_status in CATEGORY_NOTICES:
            from accounts.notices import notify
            notify(seller_category.seller.user, f'{CATEGORY_NOTICES[to_status]}: {seller_category.category.name}', note)
        return seller_category


def suspend_seller(seller_profile, *, actor, reason, request=None):
    _require_staff(actor)
    with transaction.atomic():
        profile = transition_seller(
            seller_profile,
            SellerProfile.APPROVAL_SUSPENDED,
            actor=actor,
            note=reason,
            request=request,
        )
        pause_products_for(seller=profile, actor=actor, reason=reason, request=request)
        return profile


def expire_documents(today=None, *, request=None):
    """Mark APPROVED documents past their expiry as EXPIRED and pause dependent products.

    Idempotent. Running it again changes nothing. Returns the number of
    documents expired.
    """
    today = today or timezone.localdate()
    affected_seller_ids = set()
    expired_count = 0

    with transaction.atomic():
        due = SellerDocument.objects.select_for_update().filter(
            is_current=True,
            status=SellerDocument.APPROVED,
            expires_on__lt=today,
        )
        for document in due:
            document.status = SellerDocument.EXPIRED
            document.save(update_fields=['status'])
            log_action(
                actor=None,
                action='SELLER_DOCUMENT_EXPIRED',
                target=document,
                before={'status': SellerDocument.APPROVED},
                after={'status': SellerDocument.EXPIRED, 'expires_on': document.expires_on.isoformat()},
                request=request,
            )
            affected_seller_ids.add(document.seller_id)
            expired_count += 1

        for profile in SellerProfile.objects.filter(pk__in=affected_seller_ids):
            pause_non_compliant_products(
                profile,
                actor=None,
                reason='A required document has expired',
                request=request,
            )

    return expired_count


# --- the seller's own onboarding steps ---------------------------------------------------------------------

PROFILE_FIELDS = ('business_name', 'entity_type', 'phone', 'maker_story', 'state', 'pincode')
PROFILE_REQUIRED = {
    'business_name': 'business name', 'entity_type': 'type of seller', 'phone': 'phone', 'maker_story': 'maker story',
    'state': 'state', 'pincode': 'pincode',
}
EDITABLE_PROFILE_STATUSES = (
    SellerProfile.APPROVAL_DRAFT, SellerProfile.APPROVAL_NEEDS_INFO, SellerProfile.APPROVAL_APPROVED,
    SellerProfile.APPROVAL_DOCS_SUBMITTED, SellerProfile.APPROVAL_UNDER_REVIEW,
)


def profile_gaps(seller):
    """Names of the profile items still empty, including the pick-up address."""
    seller = SellerProfile.objects.get(pk=seller.pk)
    gaps = [label for field, label in PROFILE_REQUIRED.items() if not getattr(seller, field)]
    if not seller.ship_from_addresses.filter(is_default=True, is_active=True).exists():
        gaps.append('pick-up address')
    return gaps


def update_profile(seller, *, actor, values, address, request=None):
    """Save the seller's profile and their default pick-up address (where orders ship from).

    `values`: the PROFILE_FIELDS. `address`: line1, line2 (optional) and city. The pick-up address takes its state,
    pincode and phone from the profile, so the seller types each once.
    """
    _require_seller(seller, actor)
    unexpected = set(values) - set(PROFILE_FIELDS)
    if unexpected:
        raise ValidationError(f'Unsupported profile fields: {sorted(unexpected)}.')
    with transaction.atomic():
        profile = SellerProfile.objects.select_for_update().get(pk=seller.pk)
        if profile.approval_status not in EDITABLE_PROFILE_STATUSES:
            raise ValidationError('This seller account cannot be edited right now.')
        changed = []
        for field, value in values.items():
            value = (value or '').strip() if isinstance(value, str) else value
            if getattr(profile, field) != value:
                setattr(profile, field, value)
                changed.append(field)
        profile.full_clean(exclude=['user', 'onboarding_state', 'approval_status', 'pan', 'gstin', 'legal_name'])
        profile.save()

        line1, city = (address.get('line1') or '').strip(), (address.get('city') or '').strip()
        if not line1 or not city:
            raise ValidationError('Enter the pick-up address: street and city.')
        ship_from = profile.ship_from_addresses.filter(is_default=True).first() or ShipFromAddress(
            seller=profile, is_default=True)
        wanted = {'label': 'Main pick-up', 'contact_name': profile.business_name or actor.get_full_name(),
                  'phone': profile.phone, 'line1': line1, 'line2': (address.get('line2') or '').strip(),
                  'city': city, 'state': profile.state, 'pincode': profile.pincode, 'is_active': True}
        if ship_from.pk is None or any(getattr(ship_from, k) != v for k, v in wanted.items()):
            for key, value in wanted.items():
                setattr(ship_from, key, value)
            ship_from.full_clean(exclude=['seller'])
            ship_from.save()
            changed.append('pickup_address')
        if changed:
            log_action(actor=actor, action='SELLER_PROFILE_UPDATED', target=profile, after={'fields': changed},
                       request=request)
    return profile


def apply_for_category(seller, category, *, actor, request=None):
    """Ask to sell in a category. Creates the application as PENDING_DOCS."""
    _require_seller(seller, actor)
    if seller.approval_status in (SellerProfile.APPROVAL_REJECTED, SellerProfile.APPROVAL_SUSPENDED):
        raise ValidationError('This seller account cannot apply for categories right now.')
    if not category_is_visible(category):
        raise ValidationError('That category is not open for applications.')
    with transaction.atomic():
        application, created = SellerCategory.objects.get_or_create(seller=seller, category=category)
        if not created:
            raise ValidationError('You have already applied for this category.')
        log_action(actor=actor, action='SELLER_CATEGORY_APPLIED', target=application,
                   after={'category': category.name, 'status': application.status}, request=request)
    return application


def _current_documents(seller):
    return SellerDocument.objects.filter(seller=seller, is_current=True).select_related('document_type')


def document_checklist(seller):
    """What this seller has to upload, with what is on file for each. One row per document."""
    documents = list(_current_documents(seller))
    rows = []

    def row(document_type, category=None, seller_category=None):
        on_file = next((d for d in documents if d.document_type_id == document_type.pk
                        and d.seller_category_id == (seller_category.pk if seller_category else None)), None)
        rows.append({'document_type': document_type, 'category': category, 'seller_category': seller_category,
                     'document': on_file, 'key': f'{document_type.pk}-{seller_category.pk if seller_category else 0}'})

    types = {t.code: t for t in DocumentType.objects.filter(is_active=True)}
    for code in WHOLE_SELLER_MANDATORY:
        if code in types:
            row(types[code])
    for application in SellerCategory.objects.filter(seller=seller).select_related('category').order_by('pk'):
        requirements = CategoryDocumentRequirement.objects.filter(
            category=application.category, is_mandatory=True).select_related('document_type')
        for requirement in requirements:
            if requirement.applies_to(seller):
                row(requirement.document_type, application.category, application)
    return rows


def category_documents_missing(seller_category):
    """Mandatory documents for this category application that have not been uploaded at all."""
    seller = seller_category.seller
    wanted = [r for r in document_checklist(seller) if r['seller_category'] == seller_category]
    return [r['document_type'].code for r in wanted
            if r['document'] is None or r['document'].status in (SellerDocument.REJECTED, SellerDocument.EXPIRED)]


def submit_category_for_review(seller_category, *, actor, request=None):
    """The seller asks the master to review a category application once its documents are uploaded."""
    _require_seller(seller_category.seller, actor)
    with transaction.atomic():
        application = SellerCategory.objects.select_for_update().get(pk=seller_category.pk)
        if application.status not in (SellerCategory.PENDING_DOCS, SellerCategory.NEEDS_INFO):
            raise ValidationError(f'This application is {application.get_status_display().lower()}, so it cannot be sent now.')
        missing = category_documents_missing(application)
        if missing:
            raise ValidationError('Upload these documents first: ' + ', '.join(missing) + '.')
        before = application.status
        application.status = SellerCategory.UNDER_REVIEW
        application.save(update_fields=['status'])
        log_action(actor=actor, action='SELLER_CATEGORY_STATUS_CHANGED', target=application,
                   before={'status': before}, after={'status': application.status},
                   note='Seller sent the application for review.', request=request)
    return application


def save_variant_with_stock(product, *, actor, variant=None, stock=None, request=None, staff=False, **fields):
    """Save a variant and, when `stock` is given, how many are on the shelf. One step for the seller (or the team)."""
    with transaction.atomic():
        saved = save_variant(product, actor=actor, variant=variant, request=request, staff=staff, **fields)
        if stock is not None:
            set_variant_stock(saved, actor=actor, quantity=stock, request=request, staff=staff)
    return saved


def set_variant_stock(variant, *, actor, quantity, request=None, staff=False):
    """Set units on hand at the seller's default pick-up address. Cannot go below what is reserved for orders."""
    variant = ProductVariant.objects.select_related('product__seller').get(pk=variant.pk)
    if staff:
        _require_staff(actor)
    else:
        _require_seller(variant.product.seller, actor)
    quantity = int(quantity)
    if quantity < 0:
        raise ValidationError('Stock cannot be negative.')
    ship_from = variant.product.seller.ship_from_addresses.filter(is_default=True, is_active=True).first()
    if ship_from is None:
        raise ValidationError('Add your pick-up address before entering stock.')
    with transaction.atomic():
        stock, _ = Stock.objects.select_for_update().get_or_create(variant=variant, ship_from=ship_from)
        if quantity < stock.quantity_reserved:
            raise ValidationError(f'{stock.quantity_reserved} unit(s) are reserved for open orders, so stock cannot go below that.')
        before = stock.quantity_on_hand
        if before != quantity:
            stock.quantity_on_hand = quantity
            stock.save(update_fields=['quantity_on_hand', 'updated_at'])
            log_action(actor=actor, action='STOCK_SET', target=variant, before={'on_hand': before},
                       after={'on_hand': quantity}, request=request)
    return stock


# --- the onboarding steps, in order ------------------------------------------------------------------------

STEP_PROFILE, STEP_CATEGORIES, STEP_DOCUMENTS, STEP_CONFIRM, STEP_CODE = 1, 2, 3, 4, 5
STEP_NAMES = {STEP_PROFILE: 'Profile details', STEP_CATEGORIES: 'Categories', STEP_DOCUMENTS: 'Documents',
              STEP_CONFIRM: 'Confirmation', STEP_CODE: 'Email code'}


def current_step(seller):
    """The first step that is not finished. Later steps stay closed until the ones before them are done."""
    if profile_gaps(seller):
        return STEP_PROFILE
    if not SellerCategory.objects.filter(seller=seller).exists():
        return STEP_CATEGORIES
    rows = document_checklist(seller)
    if any(r['document'] is None or r['document'].status in (SellerDocument.REJECTED, SellerDocument.EXPIRED)
           for r in rows):
        return STEP_DOCUMENTS
    return STEP_CONFIRM


def submit_application(seller, *, actor, request=None):
    """The seller has confirmed with the emailed code: send the application, and every category, to the team."""
    with transaction.atomic():
        seller = submit_documents(seller, actor=actor, declaration_accepted=True, require_profile=True, request=request)
        for application in SellerCategory.objects.filter(seller=seller, status=SellerCategory.PENDING_DOCS):
            if not category_documents_missing(application):
                submit_category_for_review(application, actor=actor, request=request)
    return seller


def information_requests(seller):
    """What the team has asked this seller to fix: the seller-level note, categories sent back, documents turned down."""
    from . import selectors
    reasons = ['NEEDS_INFO', 'REJECTED']
    categories = []
    for application in SellerCategory.objects.filter(seller=seller, status=SellerCategory.NEEDS_INFO) \
            .select_related('category'):
        categories.append({'application': application, 'reason': selectors.latest_reason(
            application, statuses=['NEEDS_INFO'], key='status')})
    documents = [r for r in document_checklist(seller)
                 if r['document'] is not None and r['document'].status == SellerDocument.REJECTED]
    return {
        'message': selectors.latest_reason(seller, statuses=['NEEDS_INFO'], key='approval_status')
        if seller.approval_status == SellerProfile.APPROVAL_NEEDS_INFO else '',
        'categories': categories, 'documents': documents,
        'open': seller.approval_status == SellerProfile.APPROVAL_NEEDS_INFO or bool(categories),
    }


def resubmit_information(seller, *, actor, request=None):
    """The seller has fixed what was asked. Send the application back, and each category that was sent back."""
    _require_seller(seller, actor)
    with transaction.atomic():
        if seller.approval_status == SellerProfile.APPROVAL_NEEDS_INFO:
            seller = submit_documents(seller, actor=actor, declaration_accepted=True, require_profile=True,
                                      request=request)
        for application in SellerCategory.objects.filter(seller=seller, status=SellerCategory.NEEDS_INFO):
            submit_category_for_review(application, actor=actor, request=request)
    return seller
