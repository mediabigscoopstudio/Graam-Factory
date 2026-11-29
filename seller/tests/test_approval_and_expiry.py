import datetime
from io import StringIO

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from accounts.models import SellerProfile, StaffProfile
from accounts.tests.helpers import make_seller, make_staff
from audit.models import AuditLog
from catalogue import constants as c
from catalogue.models import CategoryDocumentRequirement
from catalogue.tests.helpers import (
    make_category,
    make_document_type,
    make_product,
    make_seller_category,
    make_seller_document,
)
from seller import services
from seller.models import SellerCategory, SellerDocument

from .base import PrivateMediaMixin

TODAY = timezone.localdate()
FUTURE = TODAY + datetime.timedelta(days=365)
YESTERDAY = TODAY - datetime.timedelta(days=1)


class SellerCategoryApprovalTests(TestCase):
    def setUp(self):
        self.profile = make_seller('category@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.food = make_category('Food')
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        CategoryDocumentRequirement.objects.create(category=self.food, document_type=self.fssai)
        self.seller_category = make_seller_category(self.profile, self.food, status=SellerCategory.PENDING_DOCS)
        self.admin = make_staff('admin-cat@example.com', StaffProfile.ADMIN)
        self.support = make_staff('agent-cat@example.com', StaffProfile.SUPPORT_AGENT)

    def test_approval_refused_while_documents_are_missing(self):
        self.seller_category.status = SellerCategory.UNDER_REVIEW
        self.seller_category.save()
        with self.assertRaises(ValidationError):
            services.set_seller_category_status(self.seller_category, SellerCategory.APPROVED, actor=self.admin)

    def test_approval_allowed_when_documents_are_complete(self):
        make_seller_document(self.profile, self.fssai, seller_category=self.seller_category, expires_on=FUTURE)
        self.seller_category.status = SellerCategory.UNDER_REVIEW
        self.seller_category.save()
        approved = services.set_seller_category_status(
            self.seller_category, SellerCategory.APPROVED, actor=self.admin
        )
        self.assertEqual(approved.status, SellerCategory.APPROVED)
        self.assertEqual(approved.approved_by, self.admin)
        self.assertIsNotNone(approved.approved_at)

    def test_disallowed_transition_is_refused(self):
        make_seller_document(self.profile, self.fssai, seller_category=self.seller_category, expires_on=FUTURE)
        with self.assertRaises(ValidationError):
            services.set_seller_category_status(self.seller_category, SellerCategory.APPROVED, actor=self.admin)

    def test_support_agent_cannot_change_category_status(self):
        self.seller_category.status = SellerCategory.UNDER_REVIEW
        self.seller_category.save()
        with self.assertRaises(PermissionDenied):
            services.set_seller_category_status(self.seller_category, SellerCategory.NEEDS_INFO, actor=self.support)

    def test_suspending_category_pauses_only_its_live_products(self):
        make_seller_document(self.profile, self.fssai, seller_category=self.seller_category, expires_on=FUTURE)
        self.seller_category.status = SellerCategory.APPROVED
        self.seller_category.save()
        live_food = make_product(self.profile, self.food, status=c.PRODUCT_LIVE, title='Live Food')
        condiments = make_category('Condiments')
        make_seller_category(self.profile, condiments)
        live_condiment = make_product(self.profile, condiments, status=c.PRODUCT_LIVE, title='Live Chutney')

        services.set_seller_category_status(
            self.seller_category, SellerCategory.SUSPENDED, actor=self.admin, note='Review'
        )

        live_food.refresh_from_db()
        live_condiment.refresh_from_db()
        self.assertEqual(live_food.status, c.PRODUCT_PAUSED)
        self.assertEqual(live_condiment.status, c.PRODUCT_LIVE)


class SuspendSellerTests(TestCase):
    def setUp(self):
        self.profile = make_seller('suspend@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.admin = make_staff('admin-susp@example.com', StaffProfile.ADMIN)
        self.food = make_category('Food')
        make_seller_category(self.profile, self.food)
        self.live_a = make_product(self.profile, self.food, status=c.PRODUCT_LIVE, title='Pickle A')
        self.live_b = make_product(self.profile, self.food, status=c.PRODUCT_LIVE, title='Pickle B')

    def test_suspension_pauses_every_live_product_with_one_audit_row_each(self):
        services.suspend_seller(self.profile, actor=self.admin, reason='Complaint investigation')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_SUSPENDED)
        self.assertFalse(self.profile.products.filter(status=c.PRODUCT_LIVE).exists())
        paused_rows = AuditLog.objects.filter(
            action='PRODUCT_STATUS_CHANGED', after__status=c.PRODUCT_PAUSED, target_id__in=[
                str(self.live_a.pk), str(self.live_b.pk)
            ]
        )
        self.assertEqual(paused_rows.count(), 2)

    def test_suspension_refused_for_a_seller_who_is_not_approved(self):
        draft = make_seller('draft-susp@example.com')
        with self.assertRaises(ValidationError):
            services.suspend_seller(draft, actor=self.admin, reason='n/a')

    def test_suspension_requires_staff(self):
        with self.assertRaises(PermissionDenied):
            services.suspend_seller(self.profile, actor=self.profile.user, reason='self')


class ExpireDocumentsTests(PrivateMediaMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.profile = make_seller('expiry@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.food = make_category('Food')
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        CategoryDocumentRequirement.objects.create(category=self.food, document_type=self.fssai)
        self.seller_category = make_seller_category(self.profile, self.food)
        self.licence = make_seller_document(
            self.profile, self.fssai, seller_category=self.seller_category, expires_on=YESTERDAY
        )
        self.dependent = make_product(self.profile, self.food, status=c.PRODUCT_LIVE, title='Dependent Pickle')

        condiments = make_category('Condiments')
        make_seller_category(self.profile, condiments)
        self.independent = make_product(self.profile, condiments, status=c.PRODUCT_LIVE, title='Independent Chutney')

    def test_expired_document_is_marked_and_dependent_product_paused(self):
        count = services.expire_documents(today=TODAY)
        self.assertEqual(count, 1)
        self.licence.refresh_from_db()
        self.assertEqual(self.licence.status, SellerDocument.EXPIRED)
        self.dependent.refresh_from_db()
        self.assertEqual(self.dependent.status, c.PRODUCT_PAUSED)

    def test_product_without_dependency_stays_live(self):
        services.expire_documents(today=TODAY)
        self.independent.refresh_from_db()
        self.assertEqual(self.independent.status, c.PRODUCT_LIVE)

    def test_document_expiring_today_is_still_valid(self):
        self.licence.expires_on = TODAY
        self.licence.save()
        self.assertEqual(services.expire_documents(today=TODAY), 0)

    def test_is_idempotent(self):
        services.expire_documents(today=TODAY)
        audit_before = AuditLog.objects.count()
        self.assertEqual(services.expire_documents(today=TODAY), 0)
        self.assertEqual(AuditLog.objects.count(), audit_before)

    def test_expiry_is_audited_as_a_system_action(self):
        services.expire_documents(today=TODAY)
        row = AuditLog.objects.filter(action='SELLER_DOCUMENT_EXPIRED').get()
        self.assertIsNone(row.actor)
        self.assertEqual(row.target_id, str(self.licence.pk))

    def test_management_command_runs_the_same_logic(self):
        out = StringIO()
        call_command('expire_documents', stdout=out)
        self.licence.refresh_from_db()
        self.assertEqual(self.licence.status, SellerDocument.EXPIRED)
        self.assertIn('Expired 1 document(s).', out.getvalue())
