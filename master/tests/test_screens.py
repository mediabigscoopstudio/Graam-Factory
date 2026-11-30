import datetime
from io import BytesIO
import csv

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import SellerProfile
from accounts.tests.helpers import make_seller
from audit.models import AuditLog
from catalogue import constants as c
from catalogue.models import CategoryDocumentRequirement, Product
from catalogue.services import create_product, publish_product, submit_product, save_variant
from catalogue.tests.helpers import make_category, make_document_type, make_product, make_seller_category, make_seller_document
from accounts.tests.helpers import sign_in_master
from master.tests.base import MasterHostTestCase
from seller import services as seller_services
from seller.models import SellerCategory, SellerDocument
from seller.tests.base import PrivateMediaMixin, pdf_upload

FUTURE = timezone.localdate() + datetime.timedelta(days=365)
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16


class SellerApprovalEndToEndTests(PrivateMediaMixin, MasterHostTestCase):
    """A superuser takes a seller from documents to approval, then moderates and watches a product go live."""

    def setUp(self):
        super().setUp()
        self.master = self.make_master('e2e-master@example.com')
        self.user = self.make_user('e2e-seller@example.com')
        self.profile = SellerProfile.objects.create(user=self.user, business_name='Jhansi Pickles')
        self.food = make_category('Food')
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        self.pan = make_document_type('PAN')
        self.bank = make_document_type('BANK_PROOF')
        self.address = make_document_type('ADDRESS_PROOF')
        CategoryDocumentRequirement.objects.create(category=self.food, document_type=self.fssai)

    def _seller_uploads_and_submits(self):
        seller_services.upload_document(self.profile, self.pan, pdf_upload('pan.pdf'), actor=self.user)
        seller_services.upload_document(self.profile, self.bank, pdf_upload('bank.pdf'), actor=self.user)
        seller_services.upload_document(self.profile, self.address, pdf_upload('addr.pdf'), actor=self.user)
        seller_services.submit_documents(self.profile, actor=self.user, declaration_accepted=True)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)

    def test_full_path_documents_category_seller_product_and_audit(self):
        self._seller_uploads_and_submits()
        seller_category = make_seller_category(self.profile, self.food, status=SellerCategory.UNDER_REVIEW)
        licence = seller_services.upload_document(
            self.profile, self.fssai, pdf_upload('fssai.pdf'), actor=self.user,
            seller_category=seller_category, expires_on=FUTURE,
        )
        sign_in_master(self.client, self.master)

        # 1. Review each document and move the category forward.
        for document in SellerDocument.objects.filter(seller=self.profile):
            response = self.master_post(
                f'/sellers/{self.profile.pk}/documents/{document.pk}/review/', {'decision': 'APPROVED'})
            self.assertEqual(response.status_code, 302)
        licence.refresh_from_db()
        self.assertEqual(licence.status, SellerDocument.APPROVED)

        response = self.master_post(
            f'/sellers/{self.profile.pk}/categories/{seller_category.pk}/status/',
            {'to_status': SellerCategory.APPROVED})
        self.assertEqual(response.status_code, 302)
        seller_category.refresh_from_db()
        self.assertEqual(seller_category.status, SellerCategory.APPROVED)

        # 2. Approve the seller.
        response = self.master_post(f'/sellers/{self.profile.pk}/status/', {'to_status': SellerProfile.APPROVAL_APPROVED})
        self.assertEqual(response.status_code, 302)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_APPROVED)
        self.assertEqual(self.profile.approved_by, self.master)

        # 3. The seller creates and submits a product (the seller's own service path).
        product = create_product(
            self.profile, self.food, actor=self.user, title='Mango Pickle', origin_village='Village',
            origin_district='Jhansi', origin_state='Uttar Pradesh', origin_pincode='284001',
        )
        save_variant(product, actor=self.user, sku='MANGO-1', label='250g', price_paise=19900, gst_rate=5,
                     hsn_code='20019900', weight_grams=300, length_mm=100, width_mm=80, height_mm=60)
        from catalogue.models import ProductImage
        ProductImage.objects.create(product=product, file='products/t/1.png', alt_text='front', is_primary=True)
        submit_product(product, actor=self.user)

        # 4. The master moderates, and the seller publishes.
        response = self.master_post(f'/products/{product.pk}/review/decide/', {'decision': 'approve', 'check_photos': 'on', 'check_title_description': 'on', 'check_category': 'on', 'check_price': 'on', 'check_origin_story': 'on', 'check_seller_documents': 'on', 'check_licence_details': 'on'})
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_APPROVED)
        publish_product(product, actor=self.user)
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_LIVE)

        # 5. Every step is in the audit log.
        actions = set(AuditLog.objects.values_list('action', flat=True))
        for expected in ['SELLER_DOCUMENT_REVIEWED', 'SELLER_CATEGORY_STATUS_CHANGED', 'SELLER_STATUS_CHANGED',
                         'PRODUCT_STATUS_CHANGED', 'PRODUCT_CREATED']:
            self.assertIn(expected, actions)

    def test_category_approval_refused_while_documents_are_missing_and_nothing_changes(self):
        seller_category = make_seller_category(self.profile, self.food, status=SellerCategory.UNDER_REVIEW)
        sign_in_master(self.client, self.master)
        response = self.master_post(
            f'/sellers/{self.profile.pk}/categories/{seller_category.pk}/status/',
            {'to_status': SellerCategory.APPROVED})
        self.assertEqual(response.status_code, 302)
        seller_category.refresh_from_db()
        self.assertEqual(seller_category.status, SellerCategory.UNDER_REVIEW)
        messages = [str(m) for m in response.wsgi_request._messages]
        self.assertTrue(any('still missing' in m for m in messages))

    def test_needs_info_without_a_message_changes_nothing(self):
        self.profile.approval_status = SellerProfile.APPROVAL_UNDER_REVIEW
        self.profile.save()
        sign_in_master(self.client, self.master)
        self.master_post(f'/sellers/{self.profile.pk}/status/', {'to_status': SellerProfile.APPROVAL_NEEDS_INFO})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)

    def test_reject_without_a_reason_changes_nothing(self):
        self.profile.approval_status = SellerProfile.APPROVAL_UNDER_REVIEW
        self.profile.save()
        sign_in_master(self.client, self.master)
        self.master_post(f'/sellers/{self.profile.pk}/status/', {'to_status': SellerProfile.APPROVAL_REJECTED})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)

    def test_staff_cannot_move_a_seller_along_a_seller_driven_edge(self):
        sign_in_master(self.client, self.master)
        self.master_post(f'/sellers/{self.profile.pk}/status/', {'to_status': SellerProfile.APPROVAL_DOCS_SUBMITTED})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)

    def test_suspend_needs_a_reason_then_pauses_live_products(self):
        self.profile.approval_status = SellerProfile.APPROVAL_APPROVED
        self.profile.save()
        make_seller_category(self.profile, self.food)
        live = make_product(self.profile, self.food, status=c.PRODUCT_LIVE, title='Live One')
        sign_in_master(self.client, self.master)
        self.master_post(f'/sellers/{self.profile.pk}/status/', {'to_status': SellerProfile.APPROVAL_SUSPENDED})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_APPROVED)

        self.master_post(f'/sellers/{self.profile.pk}/status/',
                         {'to_status': SellerProfile.APPROVAL_SUSPENDED, 'reason': 'Complaint'})
        self.profile.refresh_from_db()
        live.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_SUSPENDED)
        self.assertEqual(live.status, c.PRODUCT_PAUSED)

    def test_reinstate_a_suspended_seller(self):
        self.profile.approval_status = SellerProfile.APPROVAL_SUSPENDED
        self.profile.save()
        sign_in_master(self.client, self.master)
        self.master_post(f'/sellers/{self.profile.pk}/status/', {'to_status': SellerProfile.APPROVAL_APPROVED})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_APPROVED)

    def test_document_reject_needs_a_reason(self):
        document = make_seller_document(self.profile, self.pan, status=SellerDocument.UPLOADED)
        sign_in_master(self.client, self.master)
        self.master_post(f'/sellers/{self.profile.pk}/documents/{document.pk}/review/', {'decision': 'REJECTED'})
        document.refresh_from_db()
        self.assertEqual(document.status, SellerDocument.UPLOADED)

    def test_document_for_another_seller_is_not_found(self):
        other = make_seller('other-doc-seller@example.com')
        document = make_seller_document(other, self.pan)
        sign_in_master(self.client, self.master)
        response = self.master_post(f'/sellers/{self.profile.pk}/documents/{document.pk}/review/', {'decision': 'APPROVED'})
        self.assertEqual(response.status_code, 404)


class ProductModerationTests(MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.master = self.make_master('mod-master@example.com')
        self.profile = make_seller('mod-seller@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.food = make_category('Food')
        self.seller_category = make_seller_category(self.profile, self.food)
        self.submitted = make_product(self.profile, self.food, status=c.PRODUCT_SUBMITTED, title='Submitted One')
        self.paused = make_product(self.profile, self.food, status=c.PRODUCT_PAUSED, title='Paused One')
        self.live = make_product(self.profile, self.food, status=c.PRODUCT_LIVE, title='Live One')
        sign_in_master(self.client, self.master)

    def test_needs_changes_requires_a_reason(self):
        self.master_post(f'/products/{self.submitted.pk}/review/decide/', {'decision': 'needs_changes'})
        self.submitted.refresh_from_db()
        self.assertEqual(self.submitted.status, c.PRODUCT_SUBMITTED)

    def test_needs_changes_with_reason_sends_it_back(self):
        self.master_post(f'/products/{self.submitted.pk}/review/decide/',
                         {'decision': 'needs_changes', 'reason': 'Photo is blurry'})
        self.submitted.refresh_from_db()
        self.assertEqual(self.submitted.status, c.PRODUCT_NEEDS_CHANGES)
        self.assertEqual(self.submitted.rejection_reason, 'Photo is blurry')

    def test_activate_a_paused_product(self):
        self.master_post(f'/products/{self.paused.pk}/activate/')
        self.paused.refresh_from_db()
        self.assertEqual(self.paused.status, c.PRODUCT_LIVE)

    def test_activate_refused_for_a_live_product(self):
        self.master_post(f'/products/{self.live.pk}/activate/')
        self.live.refresh_from_db()
        self.assertEqual(self.live.status, c.PRODUCT_LIVE)

    def test_stop_requires_a_reason_then_pauses(self):
        self.master_post(f'/products/{self.live.pk}/stop/', {})
        self.live.refresh_from_db()
        self.assertEqual(self.live.status, c.PRODUCT_LIVE)
        self.master_post(f'/products/{self.live.pk}/stop/', {'reason': 'Awaiting label check'})
        self.live.refresh_from_db()
        self.assertEqual(self.live.status, c.PRODUCT_PAUSED)

    def test_master_cannot_publish_an_approved_product(self):
        approved = make_product(self.profile, self.food, status=c.PRODUCT_APPROVED, title='Approved One')
        self.master_post(f'/products/{approved.pk}/activate/')
        approved.refresh_from_db()
        self.assertEqual(approved.status, c.PRODUCT_APPROVED)

    def test_product_detail_shows_no_edit_forms(self):
        response = self.master_get(f'/products/{self.submitted.pk}/')
        content = response.content.decode()
        self.assertNotIn('<input name="title"', content)
        self.assertNotIn('name="price_paise"', content)


class QueryCountTests(MasterHostTestCase):
    """List pages must not issue more queries as the number of rows grows."""

    def setUp(self):
        super().setUp()
        self.master = self.make_master('count-master@example.com')
        sign_in_master(self.client, self.master)
        self.food = make_category('Food')

    def _populate(self, count, prefix):
        for index in range(count):
            profile = make_seller(f'{prefix}-{index}@example.com', status=SellerProfile.APPROVAL_UNDER_REVIEW,
                                  business_name=f'{prefix} {index}')
            seller_category = make_seller_category(profile, self.food)
            make_product(profile, self.food, status=c.PRODUCT_SUBMITTED, title=f'{prefix} product {index}',
                         with_variant=True, with_image=False)
            make_seller_document(profile, make_document_type(f'DOC_{prefix}_{index}'), seller_category=seller_category)

    def _count(self, url):
        with CaptureQueriesContext(connection) as context:
            response = self.master_get(url)
        self.assertEqual(response.status_code, 200)
        return len(context.captured_queries)

    def test_list_pages_do_not_scale_with_rows(self):
        self._populate(2, 'small')
        small = {url: self._count(url) for url in ['/sellers/', '/products/', '/dashboard/']}
        self._populate(20, 'big')
        large = {url: self._count(url) for url in ['/sellers/', '/products/', '/dashboard/']}
        for url in small:
            with self.subTest(url=url):
                self.assertEqual(small[url], large[url], f'{url}: {small[url]} queries with few rows, {large[url]} with many')


class AuditScreenTests(MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.master = self.make_master('audit-master@example.com')
        sign_in_master(self.client, self.master)
        from audit.services import log_event
        log_event(actor=self.master, action='TEST_ACTION_ONE', app_label='accounts', model='user',
                  object_id=1, note='first')
        log_event(actor=None, action='OTHER_ACTION', app_label='seller', model='sellerdocument',
                  object_id=2, note='second')

    def test_list_filters_by_action(self):
        response = self.master_get('/audit/', {'action': 'TEST_ACTION'})
        self.assertContains(response, 'TEST_ACTION_ONE')
        self.assertNotContains(response, 'OTHER_ACTION')

    def test_csv_export_matches_the_filter_and_is_logged(self):
        response = self.master_get('/audit/export/', {'action': 'TEST_ACTION'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        rows = list(csv.reader(BytesIO(response.content).read().decode().splitlines()))
        self.assertEqual(rows[0][2], 'action')
        actions = [row[2] for row in rows[1:]]
        self.assertEqual(actions, ['TEST_ACTION_ONE'])
        self.assertTrue(AuditLog.objects.filter(action='MASTER_AUDIT_EXPORTED').exists())

    def test_audit_log_has_no_edit_or_delete_surface(self):
        content = self.master_get('/audit/').content.decode().lower()
        self.assertNotIn('>delete<', content)
        self.assertNotIn('>edit<', content)
        self.assertNotIn('method="post" action="/audit', content)

    def test_admin_cannot_edit_audit_rows(self):
        from django.contrib.admin.sites import site
        from audit.admin import AuditLogAdmin
        model_admin = AuditLogAdmin(AuditLog, site)
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))


class OverviewTests(MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.master = self.make_master('overview-master@example.com')
        sign_in_master(self.client, self.master)

    def test_overview_renders_counts_and_empty_orders_state(self):
        make_seller('ov-seller@example.com', status=SellerProfile.APPROVAL_UNDER_REVIEW)
        response = self.master_get('/dashboard/')
        self.assertContains(response, 'Sellers waiting for review')
        self.assertContains(response, 'Not built yet')
        self.assertContains(response, 'Orders')  # the disabled sidebar item
        self.assertContains(response, 'Soon')

    def test_disabled_sidebar_items_are_not_links(self):
        response = self.master_get('/dashboard/')
        content = response.content.decode()
        for label in ['Coupons', 'Stories', 'Messages', 'Analytics']:
            with self.subTest(label=label):
                self.assertIn(f'aria-disabled="true">{label}', content)
                self.assertNotIn(f'href="#">{label}', content)

    def test_commerce_sidebar_items_are_real_links(self):
        content = self.master_get('/dashboard/').content.decode()
        for label, path in [('Orders', '/orders/'), ('Payments', '/payments/'), ('Refunds', '/refunds/'),
                            ('Returns', '/returns/'), ('Ledger', '/ledger/'), ('Webhooks', '/webhooks/'),
                            ('Needs attention', '/attention/')]:
            with self.subTest(label=label):
                self.assertIn(f'href="{path}"', content)

    def test_component_library_renders_for_master(self):
        response = self.master_get('/ui/')
        self.assertContains(response, 'Component library')
        self.assertContains(response, 'gf-chip--lime')
