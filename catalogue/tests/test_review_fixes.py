"""Fixes after the master catalogue review: hidden categories, regulated details, read-only admin."""
from django.core.exceptions import ValidationError
from django.test import TestCase

from accounts.models import StaffProfile, User
from accounts.permissions import ADMIN
from accounts.tests.base import host_header
from accounts.tests.helpers import make_staff, sign_in_master
from catalogue import constants as c
from catalogue import services
from catalogue.admin import CategoryAdmin, ProductAdmin
from catalogue.models import Category, Product
from catalogue.services import activate_product, publish_product, review_product, submit_product
from master.tests.base import MasterHostTestCase

from .helpers import make_approved_seller, make_category, make_product, make_seller_category

TICKED = {key: True for key, _label in services.CHECKLIST}


def make_master(email='fix-master@example.com'):
    user = User.objects.create_superuser(email=email, password='pw12345!')
    StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
    return user


class HiddenCategoryBlocksVisibilityTests(TestCase):
    def setUp(self):
        self.seller = make_approved_seller()
        self.category = make_category('Handicrafts')
        make_seller_category(self.seller, self.category)
        self.master = make_master()
        self.admin = make_staff('fix-admin@example.com', ADMIN)

    def hide(self):
        services.set_category_visibility(self.category, actor=self.master, visible=False)

    def test_an_approved_product_cannot_be_published_while_its_category_is_hidden(self):
        product = make_product(self.seller, self.category, status=c.PRODUCT_APPROVED)
        self.hide()
        with self.assertRaisesMessage(ValidationError, 'hidden'):
            publish_product(product, actor=self.seller.user)
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_APPROVED)

    def test_a_paused_product_cannot_be_activated_while_its_category_is_hidden(self):
        product = make_product(self.seller, self.category, status=c.PRODUCT_PAUSED)
        self.hide()
        with self.assertRaisesMessage(ValidationError, 'hidden'):
            activate_product(product, actor=self.admin)
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_PAUSED)

    def test_showing_the_category_again_lets_both_through(self):
        approved = make_product(self.seller, self.category, status=c.PRODUCT_APPROVED, title='A')
        paused = make_product(self.seller, self.category, status=c.PRODUCT_PAUSED, title='B')
        self.hide()
        services.set_category_visibility(self.category, actor=self.master, visible=True)
        self.assertEqual(publish_product(approved, actor=self.seller.user).status, c.PRODUCT_LIVE)
        self.assertEqual(activate_product(paused, actor=self.admin).status, c.PRODUCT_LIVE)

    def test_a_hidden_parent_hides_its_child_categories_products_too(self):
        child = make_category('Pottery', parent=self.category)
        make_seller_category(self.seller, child)
        product = make_product(self.seller, child, status=c.PRODUCT_APPROVED)
        self.hide()
        with self.assertRaisesMessage(ValidationError, 'hidden'):
            publish_product(product, actor=self.seller.user)


class RegulatedProductDetailsTests(TestCase):
    def setUp(self):
        self.seller = make_approved_seller()
        self.food = make_category('Food', risk_tier='MEDIUM')
        self.crafts = make_category('Handicrafts')
        make_seller_category(self.seller, self.food)
        make_seller_category(self.seller, self.crafts)
        self.master = make_master()

    def draft(self, category, **extra):
        product = make_product(self.seller, category, status=c.PRODUCT_DRAFT, **extra)
        return product

    def test_submit_is_refused_for_a_regulated_product_without_details(self):
        product = self.draft(self.food)
        with self.assertRaisesMessage(ValidationError, 'licence or label details'):
            submit_product(product, actor=self.seller.user)
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_DRAFT)

    def test_whitespace_is_not_a_detail(self):
        product = self.draft(self.food)
        Product.objects.filter(pk=product.pk).update(regulatory_details='   ')
        with self.assertRaises(ValidationError):
            submit_product(product, actor=self.seller.user)

    def test_submit_works_once_the_details_are_there(self):
        product = self.draft(self.food)
        Product.objects.filter(pk=product.pk).update(regulatory_details='FSSAI 10000000000000')
        self.assertEqual(submit_product(product, actor=self.seller.user).status, c.PRODUCT_SUBMITTED)

    def test_a_claim_makes_a_low_risk_product_regulated(self):
        product = self.draft(self.crafts, claims=['HANDMADE'])
        with self.assertRaises(ValidationError):
            submit_product(product, actor=self.seller.user)

    def test_an_unregulated_product_needs_no_details(self):
        product = self.draft(self.crafts)
        self.assertEqual(submit_product(product, actor=self.seller.user).status, c.PRODUCT_SUBMITTED)

    def test_approve_is_refused_without_details_even_with_every_tick(self):
        product = make_product(self.seller, self.food, status=c.PRODUCT_SUBMITTED)
        with self.assertRaisesMessage(ValidationError, 'no licence or label details'):
            review_product(product, actor=self.master, decision='approve', checklist=TICKED)
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_SUBMITTED)
        Product.objects.filter(pk=product.pk).update(regulatory_details='FSSAI 10000000000000')
        self.assertEqual(review_product(product, actor=self.master, decision='approve',
                                        checklist=TICKED).status, c.PRODUCT_APPROVED)

    def test_send_back_and_reject_do_not_need_details(self):
        product = make_product(self.seller, self.food, status=c.PRODUCT_SUBMITTED, title='X')
        self.assertEqual(review_product(product, actor=self.master, decision='needs_changes', checklist={},
                                        reason='Add the licence.').status, c.PRODUCT_NEEDS_CHANGES)


class ModerateProductIsGoneTests(TestCase):
    def test_the_unchecked_approval_path_no_longer_exists(self):
        self.assertFalse(hasattr(services, 'moderate_product'))
        self.assertFalse(hasattr(services, 'MODERATION_DECISIONS'))


class AdminIsReadOnlyTests(MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.master = make_master('admin-ro-master@example.com')
        self.seller = make_approved_seller()
        self.category = make_category('Food', risk_tier='MEDIUM')
        self.other = make_category('Handicrafts')
        make_seller_category(self.seller, self.category)
        self.product = make_product(self.seller, self.category, status=c.PRODUCT_SUBMITTED)
        sign_in_master(self.client, self.master)

    def post(self, path, data):
        return self.client.post(path, data, HTTP_HOST=host_header('master'))

    def test_category_admin_has_no_add_change_or_delete(self):
        admin = CategoryAdmin(Category, None)
        request = type('R', (), {'user': self.master})()
        self.assertFalse(admin.has_add_permission(request))
        self.assertFalse(admin.has_change_permission(request, self.category))
        self.assertFalse(admin.has_delete_permission(request, self.category))

    def test_category_admin_cannot_change_or_delete_through_the_forms(self):
        change = f'/admin/catalogue/category/{self.category.pk}/change/'
        self.post(change, {'name': 'Hacked', 'slug': 'hacked', 'is_active': ''})
        self.assertEqual(self.client.get('/admin/catalogue/category/add/', HTTP_HOST=host_header('master')).status_code, 403)
        self.post(f'/admin/catalogue/category/{self.other.pk}/delete/', {'post': 'yes'})
        self.category.refresh_from_db()
        self.assertEqual((self.category.name, self.category.slug, self.category.is_active), ('Food', 'food', True))
        self.assertTrue(Category.objects.filter(pk=self.other.pk).exists())

    def test_product_admin_cannot_change_the_review_fields(self):
        before = {f: getattr(self.product, f) for f in ('status', 'category_id', 'moderated_by_id', 'moderated_at',
                                                       'rejection_reason', 'rejection_code', 'review_checklist')}
        self.post(f'/admin/catalogue/product/{self.product.pk}/change/', {
            'status': c.PRODUCT_APPROVED, 'category': self.other.pk, 'moderated_by': self.master.pk,
            'rejection_reason': 'x', 'rejection_code': 'OTHER', 'review_checklist': '{"approved": true}',
            'title': 'Renamed'})
        self.product.refresh_from_db()
        after = {f: getattr(self.product, f) for f in before}
        self.assertEqual(after, before)
        self.assertEqual(self.product.title, 'Test Pickle')

    def test_product_admin_has_no_add_only_superusers_delete_and_every_field_is_read_only(self):
        admin = ProductAdmin(Product, None)
        request = type('R', (), {'user': self.master})()
        self.assertFalse(admin.has_add_permission(request))
        self.assertTrue(admin.has_delete_permission(request, self.product))       # the master superuser may delete
        staff = type('R', (), {'user': type('U', (), {'is_active': True, 'is_superuser': False})()})()
        self.assertFalse(admin.has_delete_permission(staff, self.product))        # nobody else may
        for field in ('status', 'category', 'moderated_by', 'moderated_at', 'rejection_reason', 'rejection_code',
                      'review_checklist'):
            self.assertIn(field, admin.readonly_fields)
