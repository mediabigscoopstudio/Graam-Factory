import datetime
from itertools import product as all_pairs

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.utils import timezone

from accounts.models import SellerProfile, StaffProfile
from accounts.permissions import ADMIN, SUPER_ADMIN
from accounts.tests.helpers import make_seller, make_staff
from audit.models import AuditLog
from catalogue import constants as c
from catalogue.models import CategoryDocumentRequirement, Product
from catalogue.services import (
    PRODUCT_TRANSITIONS,
    InvalidProductTransition,
    _change_product_status,
    create_product,
    missing_claim_documents,
    missing_documents,
    moderate_product,
    pause_products_for,
    publish_product,
    submit_product,
)
from seller.models import SellerCategory, SellerDocument

from .helpers import (
    make_approved_seller,
    make_category,
    make_document_type,
    make_image,
    make_product,
    make_seller_category,
    make_seller_document,
    make_variant,
)

FUTURE = timezone.localdate() + datetime.timedelta(days=365)
PAST = timezone.localdate() - datetime.timedelta(days=1)


class CatalogueScenario(TestCase):
    """An approved seller, approved in Food, holding a valid FSSAI licence."""

    def setUp(self):
        self.profile = make_approved_seller('maker@example.com')
        self.owner = self.profile.user
        self.food = make_category('Food')
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        CategoryDocumentRequirement.objects.create(category=self.food, document_type=self.fssai)
        self.seller_category = make_seller_category(self.profile, self.food)
        self.licence = make_seller_document(
            self.profile, self.fssai, seller_category=self.seller_category, expires_on=FUTURE
        )
        self.admin = make_staff('moderator@example.com', ADMIN)
        self.support = make_staff('agent@example.com', StaffProfile.SUPPORT_AGENT)

    def _draft_product(self, **kwargs):
        return make_product(self.profile, self.food, **kwargs)


class CreateProductTests(CatalogueScenario):
    def _fields(self, **overrides):
        fields = dict(
            title='Mango Pickle',
            origin_village='Village',
            origin_district='District',
            origin_state='Uttar Pradesh',
            origin_pincode='221001',
        )
        fields.update(overrides)
        return fields

    def test_creates_a_draft_and_audits_it(self):
        product = create_product(self.profile, self.food, actor=self.owner, **self._fields())
        self.assertEqual(product.status, c.PRODUCT_DRAFT)
        self.assertEqual(product.slug, 'mango-pickle')
        self.assertTrue(AuditLog.objects.filter(action='PRODUCT_CREATED', target_id=str(product.pk)).exists())

    def test_slug_is_made_unique_per_seller(self):
        first = create_product(self.profile, self.food, actor=self.owner, **self._fields())
        second = create_product(self.profile, self.food, actor=self.owner, **self._fields())
        self.assertNotEqual(first.slug, second.slug)

    def test_refused_for_unapproved_seller(self):
        pending = make_seller('pending@example.com')
        make_seller_category(pending, self.food)
        with self.assertRaises(ValidationError):
            create_product(pending, self.food, actor=pending.user, **self._fields())

    def test_refused_for_unapproved_category(self):
        condiments = make_category('Condiments')
        make_seller_category(self.profile, condiments, status=SellerCategory.UNDER_REVIEW)
        with self.assertRaises(ValidationError):
            create_product(self.profile, condiments, actor=self.owner, **self._fields())

    def test_refused_for_category_with_no_seller_category_row(self):
        spices = make_category('Spices')
        with self.assertRaises(ValidationError):
            create_product(self.profile, spices, actor=self.owner, **self._fields())

    def test_refused_for_non_owner(self):
        stranger = make_staff('stranger@example.com', ADMIN)
        with self.assertRaises(PermissionDenied):
            create_product(self.profile, self.food, actor=stranger, **self._fields())

    def test_unsupported_field_is_refused(self):
        with self.assertRaises(ValidationError):
            create_product(self.profile, self.food, actor=self.owner, **self._fields(status='LIVE'))


class MissingDocumentsTests(CatalogueScenario):
    def test_nothing_missing_when_licence_is_approved_and_current(self):
        self.assertEqual(missing_documents(self.profile, self.food), [])

    def test_missing_when_no_document(self):
        self.licence.delete()
        self.assertEqual([r.document_type.code for r in missing_documents(self.profile, self.food)], ['FSSAI_LICENCE'])

    def test_expired_document_is_missing(self):
        self.licence.expires_on = PAST
        self.licence.save()
        self.assertEqual(len(missing_documents(self.profile, self.food)), 1)

    def test_superseded_document_is_missing(self):
        self.licence.is_current = False
        self.licence.status = SellerDocument.SUPERSEDED
        self.licence.save()
        self.assertEqual(len(missing_documents(self.profile, self.food)), 1)

    def test_unapproved_document_is_missing(self):
        self.licence.status = SellerDocument.UPLOADED
        self.licence.save()
        self.assertEqual(len(missing_documents(self.profile, self.food)), 1)

    def test_whole_seller_document_satisfies_a_category_requirement(self):
        self.licence.delete()
        make_seller_document(self.profile, self.fssai, seller_category=None, expires_on=FUTURE)
        self.assertEqual(missing_documents(self.profile, self.food), [])

    def test_requirement_skipped_when_applies_when_does_not_match(self):
        CategoryDocumentRequirement.objects.create(
            category=self.food,
            document_type=make_document_type('SHG_REGISTRATION'),
            applies_when={'entity_type': ['SHG']},
        )
        self.profile.entity_type = SellerProfile.ENTITY_PROPRIETOR
        self.profile.save()
        self.assertEqual(missing_documents(self.profile, self.food), [])


class ClaimDocumentTests(CatalogueScenario):
    def setUp(self):
        super().setUp()
        self.organic = make_document_type('ORGANIC_CERT', has_expiry=True)

    def test_handmade_needs_no_document(self):
        self.assertEqual(missing_claim_documents(self.profile, ['HANDMADE']), [])

    def test_organic_without_cert_is_missing(self):
        self.assertEqual(missing_claim_documents(self.profile, ['ORGANIC']), ['ORGANIC'])

    def test_organic_with_approved_cert_is_allowed(self):
        make_seller_document(self.profile, self.organic, expires_on=FUTURE)
        self.assertEqual(missing_claim_documents(self.profile, ['ORGANIC']), [])

    def test_organic_with_expired_cert_is_missing(self):
        make_seller_document(self.profile, self.organic, expires_on=PAST)
        self.assertEqual(missing_claim_documents(self.profile, ['ORGANIC']), ['ORGANIC'])

    def test_unknown_claim_is_reported_missing(self):
        self.assertEqual(missing_claim_documents(self.profile, ['MIRACLE']), ['MIRACLE'])


class SubmitProductTests(CatalogueScenario):
    def test_submit_succeeds_when_ready(self):
        product = self._draft_product()
        submitted = submit_product(product, actor=self.owner)
        self.assertEqual(submitted.status, c.PRODUCT_SUBMITTED)

    def test_refused_with_missing_mandatory_document(self):
        self.licence.delete()
        product = self._draft_product()
        with self.assertRaises(ValidationError):
            submit_product(product, actor=self.owner)

    def test_refused_with_expired_document(self):
        self.licence.expires_on = PAST
        self.licence.save()
        with self.assertRaises(ValidationError):
            submit_product(self._draft_product(), actor=self.owner)

    def test_refused_with_superseded_document(self):
        self.licence.is_current = False
        self.licence.status = SellerDocument.SUPERSEDED
        self.licence.save()
        with self.assertRaises(ValidationError):
            submit_product(self._draft_product(), actor=self.owner)

    def test_refused_without_variants(self):
        product = self._draft_product(with_variant=False)
        with self.assertRaises(ValidationError):
            submit_product(product, actor=self.owner)

    def test_refused_without_images(self):
        product = self._draft_product(with_image=False)
        with self.assertRaises(ValidationError):
            submit_product(product, actor=self.owner)

    def test_refused_without_a_primary_image(self):
        product = self._draft_product(with_image=False)
        make_image(product, is_primary=False)
        with self.assertRaises(ValidationError):
            submit_product(product, actor=self.owner)

    def test_refused_when_claim_lacks_document(self):
        product = self._draft_product(claims=['ORGANIC'])
        make_document_type('ORGANIC_CERT', has_expiry=True)
        with self.assertRaises(ValidationError):
            submit_product(product, actor=self.owner)

    def test_allowed_when_claim_has_approved_document(self):
        organic = make_document_type('ORGANIC_CERT', has_expiry=True)
        make_seller_document(self.profile, organic, expires_on=FUTURE)
        product = self._draft_product(claims=['ORGANIC'])
        self.assertEqual(submit_product(product, actor=self.owner).status, c.PRODUCT_SUBMITTED)

    def test_refused_for_non_owner(self):
        product = self._draft_product()
        with self.assertRaises(PermissionDenied):
            submit_product(product, actor=self.admin)

    def test_refused_from_approved(self):
        product = self._draft_product(status=c.PRODUCT_APPROVED)
        with self.assertRaises(InvalidProductTransition):
            submit_product(product, actor=self.owner)

    def test_resubmit_after_needs_changes(self):
        product = self._draft_product(status=c.PRODUCT_NEEDS_CHANGES)
        self.assertEqual(submit_product(product, actor=self.owner).status, c.PRODUCT_SUBMITTED)


class ModerationTests(CatalogueScenario):
    def setUp(self):
        super().setUp()
        self.submitted = self._draft_product(status=c.PRODUCT_SUBMITTED)

    def test_admin_can_approve(self):
        moderated = moderate_product(self.submitted, actor=self.admin, decision=c.PRODUCT_APPROVED)
        self.assertEqual(moderated.status, c.PRODUCT_APPROVED)
        self.assertEqual(moderated.moderated_by, self.admin)
        self.assertIsNotNone(moderated.moderated_at)

    def test_super_admin_can_approve(self):
        super_admin = make_staff('super@example.com', SUPER_ADMIN)
        moderated = moderate_product(self.submitted, actor=super_admin, decision=c.PRODUCT_APPROVED)
        self.assertEqual(moderated.status, c.PRODUCT_APPROVED)

    def test_seller_cannot_moderate(self):
        with self.assertRaises(PermissionDenied):
            moderate_product(self.submitted, actor=self.owner, decision=c.PRODUCT_APPROVED)

    def test_support_agent_cannot_moderate(self):
        with self.assertRaises(PermissionDenied):
            moderate_product(self.submitted, actor=self.support, decision=c.PRODUCT_APPROVED)

    def test_needs_changes_requires_reason(self):
        with self.assertRaises(ValidationError):
            moderate_product(self.submitted, actor=self.admin, decision=c.PRODUCT_NEEDS_CHANGES, reason='  ')

    def test_rejected_requires_reason_and_stores_it(self):
        with self.assertRaises(ValidationError):
            moderate_product(self.submitted, actor=self.admin, decision=c.PRODUCT_REJECTED)
        rejected = moderate_product(
            self.submitted, actor=self.admin, decision=c.PRODUCT_REJECTED, reason='Label unclear'
        )
        self.assertEqual(rejected.status, c.PRODUCT_REJECTED)
        self.assertEqual(rejected.rejection_reason, 'Label unclear')

    def test_cannot_moderate_a_draft(self):
        draft = self._draft_product(title='Draft Only')
        with self.assertRaises(InvalidProductTransition):
            moderate_product(draft, actor=self.admin, decision=c.PRODUCT_APPROVED)


class PublishTests(CatalogueScenario):
    def setUp(self):
        super().setUp()
        self.approved = self._draft_product(status=c.PRODUCT_APPROVED)

    def test_owner_publishes_an_approved_product(self):
        live = publish_product(self.approved, actor=self.owner)
        self.assertEqual(live.status, c.PRODUCT_LIVE)
        self.assertIsNotNone(live.live_at)

    def test_refused_when_seller_category_is_suspended(self):
        self.seller_category.status = SellerCategory.SUSPENDED
        self.seller_category.save()
        with self.assertRaises(ValidationError):
            publish_product(self.approved, actor=self.owner)

    def test_refused_when_seller_is_not_approved(self):
        SellerProfile.objects.filter(pk=self.profile.pk).update(approval_status=SellerProfile.APPROVAL_SUSPENDED)
        self.profile.refresh_from_db()
        with self.assertRaises(ValidationError):
            publish_product(self.approved, actor=self.owner)

    def test_refused_from_submitted(self):
        submitted = self._draft_product(title='Still Submitted', status=c.PRODUCT_SUBMITTED)
        with self.assertRaises(InvalidProductTransition):
            publish_product(submitted, actor=self.owner)

    def test_staff_cannot_publish_on_behalf_of_seller(self):
        with self.assertRaises(PermissionDenied):
            publish_product(self.approved, actor=self.admin)


class PauseTests(CatalogueScenario):
    def setUp(self):
        super().setUp()
        self.condiments = make_category('Condiments')
        self.condiment_category = make_seller_category(self.profile, self.condiments)
        self.food_live = make_product(self.profile, self.food, status=c.PRODUCT_LIVE, title='Food Live')
        self.food_live_two = make_product(self.profile, self.food, status=c.PRODUCT_LIVE, title='Food Live Two')
        self.condiment_live = make_product(self.profile, self.condiments, status=c.PRODUCT_LIVE, title='Chutney')

    def test_pause_by_seller_category_affects_only_that_category(self):
        paused = pause_products_for(
            seller_category=self.seller_category, actor=self.admin, reason='Licence review'
        )
        self.assertEqual({p.pk for p in paused}, {self.food_live.pk, self.food_live_two.pk})
        self.condiment_live.refresh_from_db()
        self.assertEqual(self.condiment_live.status, c.PRODUCT_LIVE)

    def test_pause_for_whole_seller_affects_all_live_products(self):
        paused = pause_products_for(seller=self.profile, actor=self.admin, reason='Suspended')
        self.assertEqual(len(paused), 3)
        self.assertFalse(Product.objects.filter(seller=self.profile, status=c.PRODUCT_LIVE).exists())

    def test_one_audit_row_per_paused_product(self):
        before = AuditLog.objects.filter(action='PRODUCT_STATUS_CHANGED', after__status=c.PRODUCT_PAUSED).count()
        pause_products_for(seller=self.profile, actor=self.admin, reason='Suspended')
        after = AuditLog.objects.filter(action='PRODUCT_STATUS_CHANGED', after__status=c.PRODUCT_PAUSED).count()
        self.assertEqual(after - before, 3)

    def test_requires_a_seller_or_category(self):
        with self.assertRaises(ValueError):
            pause_products_for(actor=self.admin, reason='nothing')


class TransitionTableTests(CatalogueScenario):
    def test_every_pair_not_in_table_is_refused(self):
        statuses = [s for s, _label in c.PRODUCT_STATUS_CHOICES]
        for from_status, to_status in all_pairs(statuses, statuses):
            if (from_status, to_status) in PRODUCT_TRANSITIONS:
                continue
            with self.subTest(transition=f'{from_status}->{to_status}'):
                product = self._draft_product(title=f'{from_status}-{to_status}', status=from_status)
                with self.assertRaises(InvalidProductTransition):
                    _change_product_status(product, to_status, actor=self.admin)
