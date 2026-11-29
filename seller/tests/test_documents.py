import datetime
import os

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.utils import timezone

from accounts.models import SellerProfile, StaffProfile
from accounts.tests.helpers import make_seller, make_staff
from audit.models import AuditLog
from catalogue.tests.helpers import make_category, make_document_type
from seller import services
from seller.models import SellerCategory, SellerDocument
from seller.storage import document_upload_path
from seller.validators import sniff_content_type

from .base import JPEG_BYTES, PDF_BYTES, PNG_BYTES, PrivateMediaMixin, pdf_upload, png_upload

FUTURE = timezone.localdate() + datetime.timedelta(days=365)


class UploadDocumentTests(PrivateMediaMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.profile = make_seller('upload@example.com')
        self.owner = self.profile.user
        self.pan = make_document_type('PAN')
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)

    def _upload(self, document_type=None, file=None, **kwargs):
        return services.upload_document(
            self.profile,
            document_type or self.pan,
            file or pdf_upload(),
            actor=self.owner,
            **kwargs,
        )

    def test_accepts_a_valid_pdf(self):
        document = self._upload()
        self.assertEqual(document.status, SellerDocument.UPLOADED)
        self.assertEqual(document.content_type, 'application/pdf')
        self.assertEqual(document.size_bytes, len(PDF_BYTES))
        self.assertEqual(len(document.file_sha256), 64)

    def test_refuses_a_type_not_allowed_for_the_document(self):
        self.pan.allowed_mimetypes = ['application/pdf']
        self.pan.save()
        with self.assertRaises(ValidationError):
            self._upload(file=png_upload())

    def test_refuses_content_that_does_not_match_any_signature(self):
        # Named .pdf but the bytes are plain text. Must not pass as a PDF.
        fake = pdf_upload(name='evil.pdf', payload=b'just some text, not a pdf')
        with self.assertRaises(ValidationError):
            self._upload(file=fake)

    def test_refuses_oversize_file(self):
        self.pan.max_size_mb = 1
        self.pan.save()
        big = pdf_upload(payload=PDF_BYTES + b'0' * (1024 * 1024))
        with self.assertRaises(ValidationError):
            self._upload(file=big)

    def test_refuses_empty_file(self):
        with self.assertRaises(ValidationError):
            self._upload(file=pdf_upload(payload=b''))

    def test_expiry_required_when_document_type_has_expiry(self):
        with self.assertRaises(ValidationError):
            self._upload(document_type=self.fssai)

    def test_expiry_must_follow_issue_date(self):
        with self.assertRaises(ValidationError):
            self._upload(
                document_type=self.fssai,
                issued_on=FUTURE,
                expires_on=FUTURE - datetime.timedelta(days=1),
            )

    def test_files_are_written_under_private_root_only(self):
        document = self._upload()
        stored = os.path.join(self.private_root, document.file.name)
        self.assertTrue(os.path.exists(stored))
        self.assertFalse(os.path.exists(os.path.join(self.public_root, document.file.name)))

    def test_stored_name_is_generated_not_the_uploaded_name(self):
        document = self._upload(file=pdf_upload(name='my-PAN-card.pdf'))
        self.assertNotIn('my-PAN-card', document.file.name)
        self.assertTrue(document.file.name.endswith('.pdf'))
        self.assertTrue(document.file.name.startswith(f'sellers/{self.profile.pk}/PAN/'))

    def test_stored_bytes_match_what_was_uploaded(self):
        document = self._upload()
        with open(os.path.join(self.private_root, document.file.name), 'rb') as handle:
            self.assertEqual(handle.read(), PDF_BYTES)

    def test_storage_has_no_public_url(self):
        document = self._upload()
        with self.assertRaises(NotImplementedError):
            document.file.url

    def test_replacing_supersedes_the_previous_whole_seller_document(self):
        first = self._upload()
        second = self._upload(file=pdf_upload(name='second.pdf'))
        first.refresh_from_db()
        self.assertFalse(first.is_current)
        self.assertEqual(first.status, SellerDocument.SUPERSEDED)
        self.assertTrue(second.is_current)
        self.assertEqual(
            SellerDocument.objects.filter(seller=self.profile, document_type=self.pan, is_current=True).count(),
            1,
        )

    def test_replacing_supersedes_within_a_category(self):
        category = make_category('Food')
        seller_category = SellerCategory.objects.create(seller=self.profile, category=category)
        first = self._upload(document_type=self.fssai, seller_category=seller_category, expires_on=FUTURE)
        second = self._upload(
            document_type=self.fssai, seller_category=seller_category, expires_on=FUTURE,
            file=pdf_upload(name='renewed.pdf'),
        )
        first.refresh_from_db()
        self.assertEqual(first.status, SellerDocument.SUPERSEDED)
        self.assertTrue(second.is_current)
        self.assertEqual(
            SellerDocument.objects.filter(
                seller=self.profile, document_type=self.fssai, seller_category=seller_category, is_current=True
            ).count(),
            1,
        )

    def test_category_document_does_not_supersede_whole_seller_document(self):
        whole = self._upload()
        category = make_category('Food')
        seller_category = SellerCategory.objects.create(seller=self.profile, category=category)
        self._upload(document_type=self.fssai, seller_category=seller_category, expires_on=FUTURE)
        whole.refresh_from_db()
        self.assertTrue(whole.is_current)

    def test_upload_is_audited_without_the_original_filename(self):
        self._upload(file=pdf_upload(name='ABCDE1234F-pan.pdf'))
        row = AuditLog.objects.filter(action='SELLER_DOCUMENT_UPLOADED').latest('created_at')
        self.assertNotIn('ABCDE1234F', str(row.after))

    def test_only_the_seller_can_upload(self):
        stranger = make_staff('stranger-doc@example.com', StaffProfile.ADMIN)
        with self.assertRaises(PermissionDenied):
            services.upload_document(self.profile, self.pan, pdf_upload(), actor=stranger)


class SniffTests(TestCase):
    def test_recognises_supported_signatures(self):
        self.assertEqual(sniff_content_type(PDF_BYTES), 'application/pdf')
        self.assertEqual(sniff_content_type(PNG_BYTES), 'image/png')
        self.assertEqual(sniff_content_type(JPEG_BYTES), 'image/jpeg')

    def test_unknown_bytes_return_none(self):
        self.assertIsNone(sniff_content_type(b'hello'))


class StoragePathTests(TestCase):
    def test_extension_follows_detected_type(self):
        class Fake:
            seller_id = 7
            content_type = 'image/png'

            class document_type:  # noqa: N801 - mimics the related object
                code = 'BANK_PROOF'

        path = document_upload_path(Fake(), 'anything.exe')
        self.assertTrue(path.startswith('sellers/7/BANK_PROOF/'))
        self.assertTrue(path.endswith('.png'))


class ReviewAndSubmitTests(PrivateMediaMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.profile = make_seller('review@example.com')
        self.owner = self.profile.user
        self.admin = make_staff('admin-review@example.com', StaffProfile.ADMIN)
        self.support = make_staff('agent-review@example.com', StaffProfile.SUPPORT_AGENT)
        self.pan = make_document_type('PAN')
        self.bank = make_document_type('BANK_PROOF')
        self.address = make_document_type('ADDRESS_PROOF')

    def _upload(self, document_type, name='doc.pdf'):
        return services.upload_document(self.profile, document_type, pdf_upload(name=name), actor=self.owner)

    def test_admin_can_approve(self):
        document = self._upload(self.pan)
        reviewed = services.review_document(document, actor=self.admin, decision=SellerDocument.APPROVED)
        self.assertEqual(reviewed.status, SellerDocument.APPROVED)
        self.assertEqual(reviewed.reviewed_by, self.admin)
        self.assertIsNotNone(reviewed.reviewed_at)

    def test_admin_reject_requires_a_reason(self):
        document = self._upload(self.pan)
        with self.assertRaises(ValidationError):
            services.review_document(document, actor=self.admin, decision=SellerDocument.REJECTED)
        rejected = services.review_document(
            document, actor=self.admin, decision=SellerDocument.REJECTED, reason='Blurry scan'
        )
        self.assertEqual(rejected.status, SellerDocument.REJECTED)
        self.assertEqual(rejected.reject_reason, 'Blurry scan')

    def test_support_agent_cannot_review(self):
        document = self._upload(self.pan)
        with self.assertRaises(PermissionDenied):
            services.review_document(document, actor=self.support, decision=SellerDocument.APPROVED)

    def test_seller_cannot_review_own_document(self):
        document = self._upload(self.pan)
        with self.assertRaises(PermissionDenied):
            services.review_document(document, actor=self.owner, decision=SellerDocument.APPROVED)

    def test_cannot_review_an_expired_or_superseded_document(self):
        document = self._upload(self.pan)
        document.status = SellerDocument.SUPERSEDED
        document.save()
        with self.assertRaises(ValidationError):
            services.review_document(document, actor=self.admin, decision=SellerDocument.APPROVED)

    def test_submit_refused_until_whole_seller_documents_exist(self):
        self._upload(self.pan)
        with self.assertRaises(ValidationError):
            services.submit_documents(self.profile, actor=self.owner, declaration_accepted=True)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)

    def test_submit_refused_without_accepting_the_declaration(self):
        for document_type in (self.pan, self.bank, self.address):
            self._upload(document_type, name=f'{document_type.code}.pdf')
        with self.assertRaises(ValidationError):
            services.submit_documents(self.profile, actor=self.owner, declaration_accepted=False)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)

    def test_accepting_the_declaration_goes_straight_to_under_review(self):
        for document_type in (self.pan, self.bank, self.address):
            self._upload(document_type, name=f'{document_type.code}.pdf')
        submitted = services.submit_documents(self.profile, actor=self.owner, declaration_accepted=True)
        self.assertEqual(submitted.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)

    def test_only_the_seller_can_submit(self):
        for document_type in (self.pan, self.bank, self.address):
            self._upload(document_type, name=f'{document_type.code}.pdf')
        with self.assertRaises(PermissionDenied):
            services.submit_documents(self.profile, actor=self.admin, declaration_accepted=True)

    def test_staff_can_pick_up_an_uploaded_document(self):
        document = self._upload(self.pan)
        picked = services.start_document_review(document, actor=self.admin)
        self.assertEqual(picked.status, SellerDocument.UNDER_REVIEW)
        approved = services.review_document(picked, actor=self.admin, decision=SellerDocument.APPROVED)
        self.assertEqual(approved.status, SellerDocument.APPROVED)

    def test_seller_cannot_pick_up_a_document_for_review(self):
        document = self._upload(self.pan)
        with self.assertRaises(PermissionDenied):
            services.start_document_review(document, actor=self.owner)
