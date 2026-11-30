import datetime
import tempfile

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import StaffProfile, User
from accounts.permissions import ADMIN
from accounts.tests.helpers import make_staff
from audit.models import AuditLog
from catalogue import constants as c
from catalogue.models import CategoryDocumentRequirement, ProductImage, ProductVariant
from catalogue.services import (
    InvalidProductTransition,
    activate_product,
    add_product_image,
    CHECKLIST,
    review_product,
    publish_product,
    save_variant,
    set_primary_image,
    stop_product,
    submit_product,
    update_product,
)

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
def _real_png():
    import io

    from PIL import Image
    buffer = io.BytesIO()
    Image.new('RGB', (8, 8), (10, 120, 60)).save(buffer, format='PNG')
    return buffer.getvalue()


PNG = _real_png()


class EditingScenario(TestCase):
    def setUp(self):
        self.profile = make_approved_seller('editor@example.com')
        self.owner = self.profile.user
        self.food = make_category('Food')
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        CategoryDocumentRequirement.objects.create(category=self.food, document_type=self.fssai)
        self.seller_category = make_seller_category(self.profile, self.food)
        self.licence = make_seller_document(self.profile, self.fssai, seller_category=self.seller_category,
                                            expires_on=FUTURE)
        self.admin = make_staff('admin-edit@example.com', ADMIN)

    def _product(self, status=c.PRODUCT_DRAFT, **kwargs):
        return make_product(self.profile, self.food, status=status, title=kwargs.pop('title', 'Mango Pickle'), **kwargs)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix='gf-media-test-'))
class SellerOnlyEditTests(EditingScenario):
    def test_seller_can_edit_a_draft_and_status_is_unchanged(self):
        product = self._product()
        updated = update_product(product, actor=self.owner, story='Made by our SHG in Bundelkhand')
        self.assertEqual(updated.status, c.PRODUCT_DRAFT)
        self.assertEqual(updated.story, 'Made by our SHG in Bundelkhand')

    def test_admin_cannot_edit_product_content(self):
        product = self._product()
        with self.assertRaises(PermissionDenied):
            update_product(product, actor=self.admin, story='admin change')

    def test_another_seller_cannot_edit(self):
        other = make_approved_seller('other-editor@example.com')
        product = self._product()
        with self.assertRaises(PermissionDenied):
            update_product(product, actor=other.user, story='hijack')

    def test_unknown_fields_are_refused(self):
        with self.assertRaises(ValidationError):
            update_product(self._product(), actor=self.owner, status='LIVE')

    def test_editing_a_live_product_sends_it_back_for_verification(self):
        product = self._product(status=c.PRODUCT_LIVE)
        updated = update_product(product, actor=self.owner, description='new text')
        self.assertEqual(updated.status, c.PRODUCT_SUBMITTED)

    def test_editing_an_approved_product_sends_it_back_for_verification(self):
        product = self._product(status=c.PRODUCT_APPROVED)
        self.assertEqual(update_product(product, actor=self.owner, description='x').status, c.PRODUCT_SUBMITTED)

    def test_editing_a_paused_product_sends_it_back_for_verification(self):
        product = self._product(status=c.PRODUCT_PAUSED)
        self.assertEqual(update_product(product, actor=self.owner, description='x').status, c.PRODUCT_SUBMITTED)

    def test_cannot_edit_while_under_review(self):
        product = self._product(status=c.PRODUCT_SUBMITTED)
        with self.assertRaises(ValidationError):
            update_product(product, actor=self.owner, story='too late')

    def test_every_edit_is_audited(self):
        product = self._product()
        before = AuditLog.objects.filter(action='PRODUCT_UPDATED').count()
        update_product(product, actor=self.owner, story='audit me')
        self.assertEqual(AuditLog.objects.filter(action='PRODUCT_UPDATED').count(), before + 1)

    def test_seller_can_add_and_update_variants(self):
        product = self._product(with_variant=False)
        variant = save_variant(product, actor=self.owner, sku='MANGO-250', label='250g', price_paise=19900,
                               gst_rate=5, hsn_code='20019900', weight_grams=300,
                               length_mm=100, width_mm=80, height_mm=60)
        self.assertEqual(variant.product, product)
        save_variant(product, actor=self.owner, variant=variant, price_paise=21900)
        variant.refresh_from_db()
        self.assertEqual(variant.price_paise, 21900)

    def test_admin_cannot_add_a_variant(self):
        product = self._product(with_variant=False)
        with self.assertRaises(PermissionDenied):
            save_variant(product, actor=self.admin, sku='X', label='x', price_paise=100, gst_rate=5,
                         hsn_code='2001', weight_grams=1, length_mm=1, width_mm=1, height_mm=1)

    def test_variant_of_another_product_cannot_be_edited_through_this_product(self):
        product = self._product()
        other = self._product(title='Other', with_variant=True)
        foreign = ProductVariant.objects.filter(product=other).get()
        with self.assertRaises(ValidationError):
            save_variant(product, actor=self.owner, variant=foreign, price_paise=1)

    def test_seller_can_add_images_and_move_the_primary(self):
        product = self._product(with_image=False)
        first = add_product_image(product, actor=self.owner,
                                  file=SimpleUploadedFile('a.png', PNG, content_type='image/png'),
                                  alt_text='front', is_primary=True)
        second = add_product_image(product, actor=self.owner,
                                   file=SimpleUploadedFile('b.png', PNG, content_type='image/png'),
                                   alt_text='back', is_primary=True)
        first.refresh_from_db()
        self.assertFalse(first.is_primary)
        self.assertTrue(second.is_primary)
        set_primary_image(first, actor=self.owner)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(first.is_primary)
        self.assertFalse(second.is_primary)
        self.assertEqual(ProductImage.objects.filter(product=product, is_primary=True).count(), 1)


class ActivateStopTests(EditingScenario):
    def test_admin_stops_an_active_product_with_a_reason(self):
        product = self._product(status=c.PRODUCT_LIVE)
        stopped = stop_product(product, actor=self.admin, reason='Awaiting licence check')
        self.assertEqual(stopped.status, c.PRODUCT_PAUSED)

    def test_stop_requires_a_reason(self):
        product = self._product(status=c.PRODUCT_LIVE)
        with self.assertRaises(ValidationError):
            stop_product(product, actor=self.admin, reason='  ')

    def test_seller_cannot_stop_their_own_product(self):
        product = self._product(status=c.PRODUCT_LIVE)
        with self.assertRaises(PermissionDenied):
            stop_product(product, actor=self.owner, reason='nope')

    def test_admin_activates_a_stopped_product_when_documents_are_valid(self):
        product = self._product(status=c.PRODUCT_PAUSED)
        active = activate_product(product, actor=self.admin)
        self.assertEqual(active.status, c.PRODUCT_LIVE)
        self.assertIsNotNone(active.live_at)

    def test_activation_refused_while_a_required_document_has_expired(self):
        self.licence.expires_on = PAST
        self.licence.save()
        product = self._product(status=c.PRODUCT_PAUSED)
        with self.assertRaises(ValidationError):
            activate_product(product, actor=self.admin)

    def test_activation_refused_for_the_seller(self):
        product = self._product(status=c.PRODUCT_PAUSED)
        with self.assertRaises(PermissionDenied):
            activate_product(product, actor=self.owner)

    def test_activation_refused_from_draft(self):
        with self.assertRaises(InvalidProductTransition):
            activate_product(self._product(), actor=self.admin)

    def test_stopped_product_edited_then_verified_then_published_by_seller(self):
        product = self._product(status=c.PRODUCT_PAUSED)
        product = update_product(product, actor=self.owner, description='fixed label')
        self.assertEqual(product.status, c.PRODUCT_SUBMITTED)
        master = User.objects.create_superuser(email='edit-master@example.com', password='pw12345!')
        StaffProfile.objects.create(user=master, role=StaffProfile.SUPER_ADMIN)
        product = review_product(product, actor=master, decision='approve',
                                 checklist={key: True for key, _label in CHECKLIST})
        self.assertEqual(product.status, c.PRODUCT_APPROVED)
        # Admin cannot make it visible; the seller publishes an approved product.
        with self.assertRaises(PermissionDenied):
            activate_product(product, actor=self.admin)
        live = publish_product(product, actor=self.owner)
        self.assertEqual(live.status, c.PRODUCT_LIVE)
