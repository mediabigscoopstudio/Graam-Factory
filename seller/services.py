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
from catalogue.services import missing_documents, pause_non_compliant_products, pause_products_for

from .models import SellerCategory, SellerDocument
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


def submit_documents(seller, *, actor, declaration_accepted, request=None):
    """Seller taps approve on the declaration. Submission goes straight to UNDER_REVIEW.

    Moves DRAFT to DOCS_SUBMITTED to UNDER_REVIEW in one transaction, once the
    whole-seller mandatory documents are on file. The declaration must be accepted;
    the seller's acceptance is recorded in the audit log.
    """
    _require_seller(seller, actor)
    if not declaration_accepted:
        raise ValidationError('Please read the declaration and accept it to submit your documents.')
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
