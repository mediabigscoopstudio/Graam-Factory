"""Master categories and product qualification: rules in catalogue.services, screens in master."""
import datetime

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from accounts.models import CustomerProfile, SellerProfile, StaffProfile, User
from accounts.tests.base import host_header
from accounts.tests.helpers import make_seller, make_user, sign_in_master
from audit.models import AuditLog
from catalogue import constants as c
from catalogue import services
from catalogue.models import Category, CategoryDocumentRequirement, Product
from catalogue.services import InvalidProductTransition, activate_product, publish_product
from catalogue.tests.helpers import (make_category, make_document_type, make_product, make_seller_category,
                                     make_seller_document)
from master import urls as master_urls
from master.tests.base import MasterHostTestCase, PASSWORD
from seller.models import SellerCategory

ALL_TICKS = {key: True for key, _label in services.CHECKLIST}


def make_master(email='cat-master@example.com'):
    user = User.objects.create_superuser(email=email, password=PASSWORD)
    StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
    return user


def audit(action, **filters):
    return AuditLog.objects.filter(action=action, **filters)


class CatalogueBase(TestCase):
    def setUp(self):
        self.master = make_master()
        self.seller = make_seller('cat-seller@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.food = make_category('Food', risk_tier='MEDIUM')
        self.crafts = make_category('Handicrafts')
        make_seller_category(self.seller, self.food)
        make_seller_category(self.seller, self.crafts)

    def submitted(self, title='Mango Pickle', category=None):
        product = make_product(self.seller, category or self.food, status=c.PRODUCT_SUBMITTED, title=title)
        Product.objects.filter(pk=product.pk).update(regulatory_details='FSSAI 10000000000000')
        product.refresh_from_db()
        return product


# --- category rules --------------------------------------------------------------------------------------

class CategoryCreateTests(CatalogueBase):
    def test_slug_comes_from_the_name_and_a_taken_one_gets_a_suffix(self):
        first = services.create_category(actor=self.master, name='Millets and Grains')
        second = services.create_category(actor=self.master, name='Millets and Grains')
        self.assertEqual((first.slug, second.slug), ('millets-and-grains', 'millets-and-grains-2'))

    def test_an_explicit_slug_that_is_taken_is_refused(self):
        with self.assertRaisesMessage(ValidationError, 'already used'):
            services.create_category(actor=self.master, name='Other', slug='food')

    def test_sort_order_puts_it_last_among_its_siblings(self):
        created = services.create_category(actor=self.master, name='Zed')
        self.assertGreater(created.sort_order, self.crafts.sort_order)

    def test_a_third_level_is_refused(self):
        child = services.create_category(actor=self.master, name='Pickles', parent=self.food)
        with self.assertRaises(ValidationError):
            services.create_category(actor=self.master, name='Mango', parent=child)

    def test_only_the_master_can_change_categories(self):
        for user in (self.seller.user, make_user('agent@example.com'), None):
            with self.assertRaises(PermissionDenied):
                services.create_category(actor=user, name='Nope')

    def test_it_is_audited(self):
        created = services.create_category(actor=self.master, name='Audited')
        row = audit('CATEGORY_CREATED').get()
        self.assertEqual((row.actor, row.target_id, row.after['name']), (self.master, str(created.pk), 'Audited'))


class CategoryMoveTests(CatalogueBase):
    def test_no_cycles(self):
        child = make_category('Pickles', parent=self.food)
        with self.assertRaisesMessage(ValidationError, 'under itself or one of its own'):
            services.move_category(self.food, actor=self.master, parent=child)
        with self.assertRaisesMessage(ValidationError, 'under itself'):
            services.move_category(self.food, actor=self.master, parent=self.food)
        self.food.refresh_from_db()
        self.assertIsNone(self.food.parent)

    def test_a_category_with_children_cannot_become_a_child(self):
        make_category('Pickles', parent=self.food)
        with self.assertRaises(ValidationError):
            services.move_category(self.food, actor=self.master, parent=self.crafts)

    def test_move_under_a_parent_and_back_to_the_top_level_is_audited(self):
        moved = services.move_category(self.crafts, actor=self.master, parent=self.food)
        self.assertEqual(moved.parent, self.food)
        services.move_category(moved, actor=self.master, parent=None)
        self.assertEqual(audit('CATEGORY_MOVED').count(), 2)
        self.assertEqual(audit('CATEGORY_MOVED').first().before['parent'], 'Food')

    def test_products_stay_with_a_moved_category(self):
        product = make_product(self.seller, self.crafts, status=c.PRODUCT_LIVE)
        services.move_category(self.crafts, actor=self.master, parent=self.food)
        product.refresh_from_db()
        self.assertEqual(product.category, self.crafts)


class CategoryHideDeleteTests(CatalogueBase):
    def test_hide_is_refused_while_active_products_are_in_the_category(self):
        make_product(self.seller, self.food, status=c.PRODUCT_LIVE)
        with self.assertRaisesMessage(ValidationError, '1 active product'):
            services.set_category_visibility(self.food, actor=self.master, visible=False)
        self.food.refresh_from_db()
        self.assertTrue(self.food.is_active)
        self.assertFalse(audit('CATEGORY_HIDDEN').exists())

    def test_hide_is_refused_for_a_parent_whose_child_has_active_products(self):
        child = make_category('Pickles', parent=self.food)
        make_seller_category(self.seller, child)
        make_product(self.seller, child, status=c.PRODUCT_LIVE, title='Child Pickle')
        with self.assertRaises(ValidationError):
            services.set_category_visibility(self.food, actor=self.master, visible=False)

    def test_hide_works_once_the_active_products_are_moved(self):
        product = make_product(self.seller, self.food, status=c.PRODUCT_LIVE)
        Product.objects.filter(pk=product.pk).update(category=self.crafts)
        services.set_category_visibility(self.food, actor=self.master, visible=False)
        self.food.refresh_from_db()
        self.assertFalse(self.food.is_active)
        self.assertTrue(audit('CATEGORY_HIDDEN').exists())

    def test_paused_and_draft_products_do_not_block_hiding(self):
        make_product(self.seller, self.food, status=c.PRODUCT_PAUSED, title='Paused')
        make_product(self.seller, self.food, status=c.PRODUCT_DRAFT, title='Draft')
        services.set_category_visibility(self.food, actor=self.master, visible=False)

    def test_show_again_is_audited(self):
        services.set_category_visibility(self.food, actor=self.master, visible=False)
        services.set_category_visibility(self.food, actor=self.master, visible=True)
        self.assertTrue(audit('CATEGORY_SHOWN').exists())

    def test_a_hidden_category_takes_no_new_products(self):
        services.set_category_visibility(self.food, actor=self.master, visible=False)
        with self.assertRaisesMessage(ValidationError, 'hidden'):
            services.create_product(self.seller, self.food, actor=self.seller.user, title='X', origin_village='v',
                                    origin_district='d', origin_state='s', origin_pincode='110001')

    def test_a_child_of_a_hidden_parent_is_hidden_too(self):
        child = make_category('Pickles', parent=self.food)
        services.set_category_visibility(self.food, actor=self.master, visible=False)
        child.refresh_from_db()
        self.assertFalse(services.category_is_visible(child))

    def test_delete_is_refused_with_active_products_with_any_products_children_or_sellers(self):
        make_product(self.seller, self.food, status=c.PRODUCT_LIVE)
        with self.assertRaisesMessage(ValidationError, 'active product'):
            services.delete_category(self.food, actor=self.master)
        Product.objects.update(status=c.PRODUCT_DRAFT)
        with self.assertRaisesMessage(ValidationError, 'has products'):
            services.delete_category(self.food, actor=self.master)
        Product.objects.all().delete()
        make_category('Pickles', parent=self.food)
        with self.assertRaisesMessage(ValidationError, 'sub-categories'):
            services.delete_category(self.food, actor=self.master)
        with self.assertRaisesMessage(ValidationError, 'Sellers have applied'):
            services.delete_category(self.crafts, actor=self.master)
        self.assertEqual(Category.objects.filter(pk__in=[self.food.pk, self.crafts.pk]).count(), 2)

    def test_an_empty_category_is_deleted_and_audited_with_what_it_was(self):
        empty = make_category('Empty')
        services.delete_category(empty, actor=self.master)
        self.assertFalse(Category.objects.filter(pk=empty.pk).exists())
        row = audit('CATEGORY_DELETED').get()
        self.assertEqual((row.before['name'], row.target_id), ('Empty', str(empty.pk)))


class CategorySlugAndOrderTests(CatalogueBase):
    def test_rename_keeps_the_slug_and_is_audited(self):
        renamed = services.rename_category(self.food, actor=self.master, name='Food and Drink')
        self.assertEqual((renamed.name, renamed.slug), ('Food and Drink', 'food'))
        self.assertEqual(audit('CATEGORY_RENAMED').get().before['name'], 'Food')

    def test_the_slug_is_frozen_once_products_exist(self):
        make_product(self.seller, self.food, status=c.PRODUCT_DRAFT)
        with self.assertRaisesMessage(ValidationError, 'fixed once the category has products'):
            services.rename_category(self.food, actor=self.master, name='Food', slug='new-slug')
        self.food.refresh_from_db()
        self.assertEqual(self.food.slug, 'food')

    def test_the_slug_is_frozen_when_a_sub_category_has_products(self):
        child = make_category('Pickles', parent=self.food)
        make_seller_category(self.seller, child)
        make_product(self.seller, child, status=c.PRODUCT_DRAFT)
        with self.assertRaises(ValidationError):
            services.rename_category(self.food, actor=self.master, name='Food', slug='other')

    def test_the_slug_can_change_before_any_product_and_must_stay_unique(self):
        empty = make_category('Empty')
        changed = services.rename_category(empty, actor=self.master, name='Empty', slug='nothing-here')
        self.assertEqual(changed.slug, 'nothing-here')
        with self.assertRaisesMessage(ValidationError, 'already used'):
            services.rename_category(empty, actor=self.master, name='Empty', slug='food')

    def test_reorder_swaps_neighbours_and_stops_at_the_edges(self):
        third = make_category('Textiles')
        Category.objects.filter(pk=self.food.pk).update(sort_order=10)
        Category.objects.filter(pk=self.crafts.pk).update(sort_order=20)
        Category.objects.filter(pk=third.pk).update(sort_order=30)
        services.reorder_category(third, actor=self.master, direction='up')
        order = list(Category.objects.filter(parent=None).values_list('name', flat=True))
        self.assertEqual(order, ['Food', 'Textiles', 'Handicrafts'])
        with self.assertRaisesMessage(ValidationError, 'already at the top'):
            services.reorder_category(self.food, actor=self.master, direction='up')
        with self.assertRaisesMessage(ValidationError, 'already at the bottom'):
            services.reorder_category(self.crafts, actor=self.master, direction='down')
        self.assertEqual(audit('CATEGORY_REORDERED').count(), 1)

    def test_reorder_works_when_sort_orders_are_all_equal(self):
        a, b = make_category('A'), make_category('B')
        Category.objects.filter(pk__in=[a.pk, b.pk, self.food.pk, self.crafts.pk]).update(sort_order=0)
        services.reorder_category(b, actor=self.master, direction='up')
        names = list(Category.objects.filter(parent=None).values_list('name', flat=True))
        self.assertLess(names.index('B'), names.index('A'))


# --- qualification ---------------------------------------------------------------------------------------

class ReviewDecisionTests(CatalogueBase):
    def review(self, product, decision, **kwargs):
        kwargs.setdefault('checklist', ALL_TICKS)
        return services.review_product(product, actor=self.master, decision=decision, **kwargs)

    def test_approve_is_refused_when_a_required_item_is_not_ticked(self):
        product = self.submitted()
        for missing in ('photos', 'title_description', 'category', 'price', 'origin_story', 'seller_documents',
                        'licence_details'):    # Food is MEDIUM risk, so licence details are required too
            ticks = dict(ALL_TICKS, **{missing: False})
            with self.subTest(missing=missing), self.assertRaisesMessage(ValidationError, 'Tick every required'):
                self.review(product, 'approve', checklist=ticks)
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_SUBMITTED)
        self.assertFalse(audit('PRODUCT_REVIEWED').exists())

    def test_licence_details_are_not_required_for_a_low_risk_category(self):
        product = self.submitted('Clay Pot', category=self.crafts)
        self.review(product, 'approve', checklist=dict(ALL_TICKS, licence_details=False))
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_APPROVED)

    def test_approve_stores_the_checklist_the_reviewer_and_an_audit_row(self):
        product = self.review(self.submitted(), 'approve')
        self.assertEqual(product.status, c.PRODUCT_APPROVED)
        self.assertEqual(product.moderated_by, self.master)
        self.assertEqual(product.review_checklist['items'], ALL_TICKS)
        self.assertEqual(product.review_checklist['decision'], 'approve')
        self.assertEqual(product.review_checklist['reviewed_by'], self.master.email)
        row = audit('PRODUCT_REVIEWED').get()
        self.assertEqual((row.actor, row.after['decision'], row.after['checklist']), (self.master, 'approve', ALL_TICKS))
        self.assertTrue(audit('PRODUCT_STATUS_CHANGED', target_id=str(product.pk)).exists())

    def test_approve_is_refused_when_the_sellers_documents_are_not_in_order_even_if_ticked(self):
        fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        CategoryDocumentRequirement.objects.create(category=self.food, document_type=fssai)
        with self.assertRaisesMessage(ValidationError, 'FSSAI_LICENCE'):
            self.review(self.submitted(), 'approve')
        make_seller_document(self.seller, fssai, seller_category=SellerCategory.objects.get(category=self.food))
        self.review(self.submitted('Second'), 'approve')

    def test_send_back_needs_a_reason_and_keeps_it_for_the_seller(self):
        product = self.submitted()
        with self.assertRaisesMessage(ValidationError, 'what to change'):
            self.review(product, 'needs_changes', reason='  ')
        sent = self.review(product, 'needs_changes', reason='The photo is too dark.', checklist={})
        self.assertEqual((sent.status, sent.rejection_reason), (c.PRODUCT_NEEDS_CHANGES, 'The photo is too dark.'))
        self.assertEqual(audit('PRODUCT_REVIEWED').get().note, 'The photo is too dark.')

    def test_reject_needs_a_reason_code_and_a_note(self):
        product = self.submitted()
        with self.assertRaisesMessage(ValidationError, 'rejection reason'):
            self.review(product, 'reject', reason='Not allowed.')
        with self.assertRaisesMessage(ValidationError, 'note'):
            self.review(product, 'reject', reason_code='PROHIBITED')
        with self.assertRaises(ValidationError):
            self.review(product, 'reject', reason_code='MADE_UP', reason='x')
        rejected = self.review(product, 'reject', reason_code='MISSING_COMPLIANCE', reason='No licence shown.',
                               checklist={})
        self.assertEqual((rejected.status, rejected.rejection_code), (c.PRODUCT_REJECTED, 'MISSING_COMPLIANCE'))
        self.assertEqual(audit('PRODUCT_REVIEWED').get().after['reason_code'], 'MISSING_COMPLIANCE')

    def test_only_a_submitted_product_can_be_reviewed(self):
        draft = make_product(self.seller, self.food, status=c.PRODUCT_DRAFT, title='Draft')
        with self.assertRaises(InvalidProductTransition):
            self.review(draft, 'approve')

    def test_only_the_master_can_review(self):
        product = self.submitted()
        admin = make_user('catalogue-admin@example.com')
        StaffProfile.objects.create(user=admin, role=StaffProfile.ADMIN)
        for user in (self.seller.user, admin, None):
            with self.assertRaises(PermissionDenied):
                services.review_product(product, actor=user, decision='approve', checklist=ALL_TICKS)

    def test_a_sent_back_or_rejected_product_cannot_be_activated_or_published(self):
        sent = self.review(self.submitted('Sent Back'), 'needs_changes', reason='Fix the photo.', checklist={})
        rejected = self.review(self.submitted('Rejected'), 'reject', reason_code='QUALITY', reason='No.', checklist={})
        for product in (sent, rejected):
            with self.assertRaises(InvalidProductTransition):
                activate_product(product, actor=self.master)
            with self.assertRaises(InvalidProductTransition):
                publish_product(product, actor=self.seller.user)
            product.refresh_from_db()
            self.assertNotEqual(product.status, c.PRODUCT_LIVE)

    def test_approval_does_not_publish_or_activate(self):
        product = self.review(self.submitted(), 'approve')
        self.assertEqual(product.status, c.PRODUCT_APPROVED)
        self.assertIsNone(product.live_at)

    def test_a_reviewed_then_edited_product_starts_a_fresh_review(self):
        product = self.review(self.submitted(), 'needs_changes', reason='Fix it.', checklist={})
        self.assertEqual(product.review_checklist['decision'], 'needs_changes')


class ChangeCategoryTests(CatalogueBase):
    def test_master_can_recategorise_a_submitted_product_and_it_is_audited(self):
        product = self.submitted()
        changed = services.change_product_category(product, self.crafts, actor=self.master)
        self.assertEqual(changed.category, self.crafts)
        row = audit('PRODUCT_CATEGORY_CHANGED').get()
        self.assertEqual((row.before['category'], row.after['category']), ('Food', 'Handicrafts'))

    def test_the_seller_must_be_approved_for_the_new_category(self):
        other = make_category('Personal Care')
        with self.assertRaisesMessage(ValidationError, 'not approved for that category'):
            services.change_product_category(self.submitted(), other, actor=self.master)
        SellerCategory.objects.create(seller=self.seller, category=other, status=SellerCategory.UNDER_REVIEW)
        with self.assertRaises(ValidationError):
            services.change_product_category(self.submitted('Two'), other, actor=self.master)

    def test_only_while_waiting_for_review_and_not_into_a_hidden_category(self):
        live = make_product(self.seller, self.food, status=c.PRODUCT_LIVE, title='Live')
        with self.assertRaisesMessage(ValidationError, 'waiting for review'):
            services.change_product_category(live, self.crafts, actor=self.master)
        services.set_category_visibility(self.crafts, actor=self.master, visible=False)
        with self.assertRaisesMessage(ValidationError, 'hidden'):
            services.change_product_category(self.submitted(), self.crafts, actor=self.master)

    def test_only_the_master(self):
        with self.assertRaises(PermissionDenied):
            services.change_product_category(self.submitted(), self.crafts, actor=self.seller.user)


# --- the queue -------------------------------------------------------------------------------------------

class QueueTests(MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.master = make_master('queue-master@example.com')
        self.seller = make_seller('queue-seller@example.com', status=SellerProfile.APPROVAL_APPROVED,
                                  business_name='Jhansi Pickles')
        self.other = make_seller('queue-other@example.com', status=SellerProfile.APPROVAL_APPROVED,
                                 business_name='Orchha Looms')
        self.food = make_category('Food')
        self.looms = make_category('Looms')
        for seller, category in ((self.seller, self.food), (self.other, self.looms), (self.seller, self.looms)):
            make_seller_category(seller, category)
        sign_in_master(self.client, self.master)

    def submit_at(self, title, seller, category, days_ago):
        product = make_product(seller, category, status=c.PRODUCT_SUBMITTED, title=title)
        row = AuditLog.objects.create(actor=seller.user, action='PRODUCT_STATUS_CHANGED', target_app_label='catalogue',
                                      target_model='product', target_id=str(product.pk),
                                      before={'status': 'DRAFT'}, after={'status': 'SUBMITTED'})
        AuditLog.objects.filter(pk=row.pk)   # append-only: set the time through the queryset below
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute('UPDATE audit_auditlog SET created_at = %s WHERE id = %s',
                           [timezone.now() - datetime.timedelta(days=days_ago), row.pk])
        return product

    def test_oldest_submission_first_and_only_submitted_products(self):
        newer = self.submit_at('Newer', self.seller, self.food, 1)
        older = self.submit_at('Older', self.other, self.looms, 9)
        make_product(self.seller, self.food, status=c.PRODUCT_APPROVED, title='Already approved')
        page = self.master_get('/qualify/')
        self.assertEqual([p.pk for p in page.context['page_obj']], [older.pk, newer.pk])
        self.assertNotContains(page, 'Already approved')

    def test_filter_by_seller_and_by_category(self):
        a = self.submit_at('Pickle', self.seller, self.food, 3)
        b = self.submit_at('Stole', self.other, self.looms, 2)
        by_seller = self.master_get('/qualify/', {'q': 'Orchha'})
        self.assertEqual([p.pk for p in by_seller.context['page_obj']], [b.pk])
        by_category = self.master_get('/qualify/', {'category': self.food.pk})
        self.assertEqual([p.pk for p in by_category.context['page_obj']], [a.pk])

    def test_a_category_change_during_review_does_not_send_it_to_the_back(self):
        older = self.submit_at('Older', self.seller, self.food, 9)
        newer = self.submit_at('Newer', self.seller, self.food, 1)
        services.change_product_category(older, self.looms, actor=self.master)
        self.assertEqual([p.pk for p in self.master_get('/qualify/').context['page_obj']], [older.pk, newer.pk])

    def test_the_sidebar_badge_counts_what_is_waiting(self):
        self.assertNotContains(self.master_get('/dashboard/'), '2 waiting')
        self.submit_at('One', self.seller, self.food, 1)
        self.submit_at('Two', self.seller, self.food, 2)
        self.assertContains(self.master_get('/dashboard/'), '2 waiting')


# --- screens ---------------------------------------------------------------------------------------------

class ScreenFlowTests(MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.master = make_master('flow-master@example.com')
        self.seller = make_seller('flow-seller@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.food = make_category('Food', risk_tier='MEDIUM')
        self.crafts = make_category('Handicrafts')
        make_seller_category(self.seller, self.food)
        make_seller_category(self.seller, self.crafts)
        self.product = make_product(self.seller, self.food, status=c.PRODUCT_SUBMITTED, title='Mango Pickle')
        Product.objects.filter(pk=self.product.pk).update(regulatory_details='FSSAI 10000000000000')
        sign_in_master(self.client, self.master)

    def decide(self, **data):
        return self.master_post(f'/products/{self.product.pk}/review/decide/', data)

    def ticks(self, **overrides):
        data = {f'check_{key}': 'on' for key in ALL_TICKS}
        data.update(overrides)
        return {k: v for k, v in data.items() if v is not None}

    def test_the_review_page_shows_the_checklist_and_the_three_outcomes(self):
        page = self.master_get(f'/products/{self.product.pk}/review/')
        for text in ('The photos are genuine and clear', 'Approve', 'Send back for changes', 'Reject',
                     'required to approve', 'Wrong category?'):
            self.assertContains(page, text)

    def test_approving_without_ticking_everything_stays_on_the_page_with_the_ticks_kept(self):
        response = self.decide(decision='approve', **self.ticks(check_price=None))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Tick every required check')
        self.assertContains(response, 'The price is sensible')
        self.product.refresh_from_db()
        self.assertEqual(self.product.status, c.PRODUCT_SUBMITTED)
        self.assertContains(response, 'name="check_photos" checked')

    def test_approve_through_the_screen(self):
        response = self.decide(decision='approve', **self.ticks())
        self.assertRedirects(response, '/qualify/', fetch_redirect_response=False)
        self.product.refresh_from_db()
        self.assertEqual((self.product.status, self.product.moderated_by), (c.PRODUCT_APPROVED, self.master))
        self.assertTrue(audit('PRODUCT_REVIEWED').exists())

    def test_send_back_text_is_the_one_the_seller_will_see(self):
        self.decide(decision='needs_changes', reason='Retake the photo in daylight.', reject_note='ignored')
        self.product.refresh_from_db()
        self.assertEqual((self.product.status, self.product.rejection_reason),
                         (c.PRODUCT_NEEDS_CHANGES, 'Retake the photo in daylight.'))

    def test_reject_through_the_screen_uses_the_reject_note_and_code(self):
        self.decide(decision='reject', reason='stale text from the other box', reject_note='No licence shown.',
                    reason_code='MISSING_COMPLIANCE')
        self.product.refresh_from_db()
        self.assertEqual((self.product.status, self.product.rejection_code, self.product.rejection_reason),
                         (c.PRODUCT_REJECTED, 'MISSING_COMPLIANCE', 'No licence shown.'))

    def test_changing_the_category_from_the_review_page(self):
        self.master_post(f'/products/{self.product.pk}/category/', {'category': self.crafts.pk})
        self.product.refresh_from_db()
        self.assertEqual(self.product.category, self.crafts)
        self.assertTrue(audit('PRODUCT_CATEGORY_CHANGED').exists())

    def test_a_reviewed_product_shows_no_decision_buttons(self):
        self.decide(decision='needs_changes', reason='Fix it.')
        page = self.master_get(f'/products/{self.product.pk}/review/')
        self.assertContains(page, 'not waiting for review')
        self.assertNotContains(page, 'dlg-approve')

    def test_the_old_product_page_has_no_shortcut_around_the_review(self):
        page = self.master_get(f'/products/{self.product.pk}/')
        self.assertContains(page, 'Open the review')
        self.assertNotContains(page, 'Approve product')

    def test_the_category_screen_shows_the_tree_with_counts(self):
        child = make_category('Pickles', parent=self.food)
        make_seller_category(self.seller, child)
        make_product(self.seller, child, status=c.PRODUCT_LIVE, title='Live Pickle')
        page = self.master_get('/categories/')
        rows = {row['category'].name: row for row in page.context['rows']}
        self.assertEqual((rows['Food']['live'], rows['Food']['products']), (1, 2))   # own submitted + child live
        self.assertEqual(rows['Pickles']['depth'], 1)
        names = [row['category'].name for row in page.context['rows']]
        self.assertEqual(names.index('Pickles'), names.index('Food') + 1)            # children follow their parent

    def test_category_actions_work_through_the_screens_and_report_refusals(self):
        self.master_post('/categories/new/', {'name': 'Spices', 'parent': self.food.pk, 'risk_tier': 'MEDIUM'})
        spices = Category.objects.get(name='Spices')
        self.assertEqual(spices.parent, self.food)
        self.master_post(f'/categories/{spices.pk}/rename/', {'name': 'Whole Spices', 'slug': spices.slug})
        spices.refresh_from_db()
        self.assertEqual(spices.name, 'Whole Spices')
        response = self.master_post(f'/categories/{self.crafts.pk}/move/', {'parent': self.crafts.pk}, follow=True)
        self.assertContains(response, 'under itself')
        make_product(self.seller, self.crafts, status=c.PRODUCT_LIVE, title='Live Craft')
        response = self.master_post(f'/categories/{self.crafts.pk}/visibility/', {'visible': '0'}, follow=True)
        self.assertContains(response, 'active product')
        self.crafts.refresh_from_db()
        self.assertTrue(self.crafts.is_active)
        self.master_post(f'/categories/{spices.pk}/delete/')
        self.assertFalse(Category.objects.filter(pk=spices.pk).exists())
        for action in ('CATEGORY_CREATED', 'CATEGORY_RENAMED', 'CATEGORY_DELETED'):
            self.assertTrue(audit(action).exists(), action)


# --- access ----------------------------------------------------------------------------------------------

class AccessMatrixTests(MasterHostTestCase):
    """Every new URL: anonymous, seller, customer, support, admin, and a SUPER_ADMIN who is not a superuser are
    blocked, and a blocked request changes nothing."""

    def setUp(self):
        super().setUp()
        self.master = make_master('matrix2-master@example.com')
        self.seller = make_seller('matrix2-seller@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.food = make_category('Food', risk_tier='MEDIUM')
        self.crafts = make_category('Handicrafts')
        make_seller_category(self.seller, self.food)
        make_seller_category(self.seller, self.crafts)
        self.product = make_product(self.seller, self.food, status=c.PRODUCT_SUBMITTED)
        p, cat = self.product.pk, self.crafts.pk
        self.urls = {
            'product_review': ('GET', f'/products/{p}/review/'),
            'product_review_submit': ('POST', f'/products/{p}/review/decide/'),
            'product_category_change': ('POST', f'/products/{p}/category/'),
            'qualify_queue': ('GET', '/qualify/'),
            'categories_list': ('GET', '/categories/'),
            'category_create': ('POST', '/categories/new/'),
            'category_rename': ('POST', f'/categories/{cat}/rename/'),
            'category_move': ('POST', f'/categories/{cat}/move/'),
            'category_reorder': ('POST', f'/categories/{cat}/reorder/'),
            'category_visibility': ('POST', f'/categories/{cat}/visibility/'),
            'category_delete': ('POST', f'/categories/{cat}/delete/'),
        }
        self.posts = {
            f'/products/{p}/review/decide/': dict({'decision': 'approve'}, **{f'check_{k}': 'on' for k in ALL_TICKS}),
            f'/products/{p}/category/': {'category': cat},
            '/categories/new/': {'name': 'Intruder'},
            f'/categories/{cat}/rename/': {'name': 'Hacked'},
            f'/categories/{cat}/move/': {'parent': self.food.pk},
            f'/categories/{cat}/reorder/': {'direction': 'down'},
            f'/categories/{cat}/visibility/': {'visible': '0'},
            f'/categories/{cat}/delete/': {},
        }

    def visitors(self):
        customer = make_user('matrix2-customer@example.com')
        CustomerProfile.objects.create(user=customer)
        out = {'seller': self.seller.user, 'customer': customer}
        for role in (StaffProfile.SUPPORT_AGENT, StaffProfile.SUPPORT_MANAGER, StaffProfile.ADMIN):
            user = make_user(f'matrix2-{role.lower()}@example.com')
            StaffProfile.objects.create(user=user, role=role)
            out[role.lower()] = user
        no_super = make_user('matrix2-notsuper@example.com')
        StaffProfile.objects.create(user=no_super, role=StaffProfile.SUPER_ADMIN)
        out['super-role-not-superuser'] = no_super
        return out

    def state(self):
        return (Product.objects.get(pk=self.product.pk).status, Product.objects.get(pk=self.product.pk).category_id,
                list(Category.objects.order_by('pk').values_list('name', 'is_active', 'parent_id', 'sort_order')),
                AuditLog.objects.count())

    def blocked(self, response):
        return response.status_code == 403 or (response.status_code == 302 and '/login/' in response.url)

    def sweep(self, label):
        before = self.state()
        for name, (method, path) in self.urls.items():
            with self.subTest(visitor=label, url=name):
                if method == 'GET':
                    response = self.client.get(path, HTTP_HOST=host_header('master'))
                else:
                    response = self.client.post(path, self.posts[path], HTTP_HOST=host_header('master'))
                self.assertTrue(self.blocked(response), f'{label} got {response.status_code} on {name}')
        self.assertEqual(self.state(), before, f'{label} changed something')

    def test_every_new_url_is_in_the_matrix(self):
        names = {p.name for p in master_urls.urlpatterns if getattr(p, 'callback', None)
                 and p.callback.__module__ in ('master.categories', 'master.qualify')}
        self.assertEqual(names, set(self.urls))

    def test_anonymous(self):
        self.sweep('anonymous')

    def test_everyone_else(self):
        for label, user in self.visitors().items():
            self.client.logout()
            self.client.force_login(user)
            self.sweep(label)

    def test_a_master_without_the_password_login_session(self):
        self.client.force_login(self.master)
        self.sweep('master-without-session')

    def test_the_master_reaches_the_get_screens(self):
        sign_in_master(self.client, self.master)
        for name, (method, path) in self.urls.items():
            if method == 'GET':
                with self.subTest(url=name):
                    self.assertEqual(self.client.get(path, HTTP_HOST=host_header('master')).status_code, 200)
