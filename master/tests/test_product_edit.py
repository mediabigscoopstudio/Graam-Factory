"""The team can edit any product, in any status, and the status never changes because of it."""
import io

from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from accounts.models import SellerProfile
from accounts.tests.helpers import make_seller, sign_in_master
from audit.models import AuditLog
from catalogue import constants as c
from catalogue.models import Product
from catalogue.tests.helpers import make_category, make_product, make_seller_category, make_variant
from master.tests.base import MasterHostTestCase
from seller.models import ShipFromAddress, Stock
from seller.tests.base import PrivateMediaMixin

BASICS = {'title': 'Edited by the team', 'origin_village': 'Orchha', 'origin_district': 'Niwari',
          'origin_state': 'Madhya Pradesh', 'origin_pincode': '472246'}
VARIANT = {'sku': 'TEAM-1', 'label': '500 g', 'price': '299.00', 'mrp': '349.00', 'stock': '25', 'gst_rate': '5',
           'hsn_code': '20019900', 'weight_grams': '550', 'length_mm': '100', 'width_mm': '80', 'height_mm': '60'}


def png():
    buffer = io.BytesIO()
    Image.new('RGB', (24, 24), (10, 120, 60)).save(buffer, format='PNG')
    return SimpleUploadedFile('team.png', buffer.getvalue(), content_type='image/png')


class ProductEditTests(PrivateMediaMixin, MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.master = self.make_master('edit-master@example.com')
        self.profile = make_seller('edit-seller@example.com', status=SellerProfile.APPROVAL_APPROVED)
        ShipFromAddress.objects.create(
            seller=self.profile, label='Main', contact_name='Sunita', phone='+919876543210', line1='1 Road',
            city='Orchha', state='Madhya Pradesh', pincode='472246', is_default=True, is_active=True)
        self.food = make_category('Food')
        self.crafts = make_category('Crafts')
        make_seller_category(self.profile, self.food)
        self.product = make_product(self.profile, self.food, status=c.PRODUCT_SUBMITTED, title='Original')
        self.url = f'/products/{self.product.pk}/edit/'
        self.step = lambda n: f'{self.url}step/{n}/'
        sign_in_master(self.client, self.master)

    def test_every_step_opens_for_every_status_and_the_old_address_goes_to_step_1(self):
        for status in (c.PRODUCT_DRAFT, c.PRODUCT_SUBMITTED, c.PRODUCT_NEEDS_CHANGES, c.PRODUCT_APPROVED,
                       c.PRODUCT_REJECTED, c.PRODUCT_LIVE, c.PRODUCT_PAUSED):
            Product.objects.filter(pk=self.product.pk).update(status=status)
            for n in (1, 2, 3, 4, 5):
                self.assertEqual(self.master_get(self.step(n)).status_code, 200, (status, n))
        self.assertTrue(self.master_get(self.url).url.endswith('/edit/step/1/'))
        self.assertEqual(self.master_get(self.step(9)).status_code, 404)
        self.assertContains(self.master_get(f'/products/{self.product.pk}/'), self.url)
        self.assertContains(self.master_get('/products/'), self.url)

    def test_basics_can_be_changed_on_a_product_that_is_waiting_for_review_without_changing_its_status(self):
        response = self.master_post(self.step(1), dict(BASICS, category=self.food.pk), follow=True)
        self.assertEqual(response.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual((self.product.title, self.product.status), ('Edited by the team', c.PRODUCT_SUBMITTED))
        row = AuditLog.objects.get(action='PRODUCT_EDITED_BY_STAFF')
        self.assertEqual(row.actor, self.master)

    def test_the_category_can_be_changed_even_when_the_seller_never_applied_for_it(self):
        self.master_post(self.step(1), dict(BASICS, category=self.crafts.pk))
        self.product.refresh_from_db()
        self.assertEqual(self.product.category, self.crafts)
        self.assertTrue(AuditLog.objects.filter(action='PRODUCT_CATEGORY_CHANGED').exists())

    def test_a_rejected_product_and_a_live_product_can_both_be_edited_and_stay_as_they_are(self):
        for status in (c.PRODUCT_REJECTED, c.PRODUCT_LIVE):
            Product.objects.filter(pk=self.product.pk).update(status=status)
            self.master_post(self.step(2), {
                'description': f'Fixed for {status}', 'story': 'S', 'regulatory_details': 'FSSAI 1', 'claims': []})
            self.product.refresh_from_db()
            self.assertEqual((self.product.status, self.product.description), (status, f'Fixed for {status}'))

    def test_a_variant_can_be_added_and_edited_with_stock(self):
        self.master_post(f'{self.url}variants/', VARIANT)
        variant = self.product.variants.get(sku='TEAM-1')
        self.assertEqual((variant.price_paise, Stock.objects.get(variant=variant).quantity_on_hand), (29900, 25))
        self.master_post(f'{self.url}variants/', dict(VARIANT, variant=variant.pk, price='310.00', stock='7'))
        variant.refresh_from_db()
        self.assertEqual((variant.price_paise, Stock.objects.get(variant=variant).quantity_on_hand), (31000, 7))

    def test_photos_can_be_added_made_main_and_removed(self):
        first = self.product.images.get(is_primary=True)                  # make_product already gave it a main photo
        self.master_post(f'{self.url}photos/add/', {'file': png(), 'alt_text': 'From the team'})
        second = self.product.images.exclude(pk=first.pk).get()
        self.master_post(f'{self.url}photos/{second.pk}/primary/')
        self.assertTrue(self.product.images.get(pk=second.pk).is_primary)
        self.master_post(f'{self.url}photos/{second.pk}/remove/')
        self.assertEqual(self.product.images.count(), 1)

    def test_a_bad_form_is_shown_again_with_the_errors_and_nothing_is_saved(self):
        response = self.master_post(self.step(1), dict(BASICS, category=self.food.pk, title=''))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'gf-errorlist')
        self.product.refresh_from_db()
        self.assertEqual(self.product.title, 'Original')

    def test_a_value_the_service_refuses_is_reported_and_nothing_is_saved(self):
        response = self.master_post(self.step(1), dict(BASICS, category=self.food.pk, origin_pincode='12'),
                                    follow=True)
        self.assertTrue(any('pincode' in str(m).lower() or '6' in str(m) for m in response.context['messages']))
        self.product.refresh_from_db()
        self.assertEqual((self.product.title, self.product.origin_pincode == '12'), ('Original', False))

    def test_nobody_but_the_master_session_can_edit(self):
        from django.test import Client
        from accounts.tests.base import host_header
        stranger = Client()
        stranger.force_login(self.profile.user)                          # a seller's login does not work on master
        for method, path in (('get', self.url), ('post', self.step(1))):
            response = getattr(stranger, method)(path, HTTP_HOST=host_header('master'))
            self.assertEqual(response.status_code, 302, path)
            self.assertIn('/login/', response.url)
        anonymous = Client()
        self.assertEqual(anonymous.get(self.url, HTTP_HOST=host_header('master')).status_code, 302)
        self.product.refresh_from_db()
        self.assertEqual(self.product.title, 'Original')

    def test_the_service_refuses_anyone_who_is_not_on_the_team(self):
        from django.core.exceptions import PermissionDenied
        from catalogue.services import update_product
        with self.assertRaises(PermissionDenied):
            update_product(self.product, actor=self.profile.user, staff=True, title='Sneaky')

    def test_the_five_steps_show_the_same_stepper_and_all_are_open(self):
        page = self.master_get(self.step(3))
        for name in ('Basics', 'Details', 'Variants', 'Photos', 'Review'):
            self.assertContains(page, name)
        self.assertContains(page, 'Step 3 of 5')
        self.assertNotContains(page, 'is-locked')
        self.assertContains(page, self.step(5))

    def test_saving_a_step_moves_to_the_next_and_save_and_close_goes_back_to_the_product(self):
        response = self.master_post(self.step(1), dict(BASICS, category=self.food.pk))
        self.assertTrue(response.url.endswith('/edit/step/2/'))
        closed = self.master_post(self.step(2), {'description': 'D', 'story': '', 'regulatory_details': '', 'claims': [], 'exit': '1'})
        self.assertEqual(closed.url, f'/products/{self.product.pk}/')

    def test_the_review_step_lists_what_the_seller_is_missing(self):
        self.product.variants.all().delete()
        page = self.master_get(self.step(5))
        self.assertContains(page, 'Still missing before the seller can submit it')
        self.assertContains(page, 'Add at least one variant')

    def test_steps_3_to_5_do_not_take_a_form_post(self):
        self.assertEqual(self.master_post(self.step(3), {}).status_code, 405)
