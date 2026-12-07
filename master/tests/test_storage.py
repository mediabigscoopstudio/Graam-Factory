"""Master storage & cleanup: planning, safe deletion, orphans, access and audit."""
import os
from unittest import mock
from uuid import uuid4

from django.core.cache import cache
from django.utils import timezone

from accounts.models import SellerProfile
from accounts.tests.helpers import make_seller, sign_in_master
from audit.models import AuditLog
from catalogue import constants as c
from catalogue.models import ProductImage
from catalogue.tests.helpers import make_category, make_document_type, make_image, make_product, make_seller_category
from master import storage
from master.tests.base import MasterHostTestCase
from orders.models import OrderItem
from orders.services import create_order
from orders.tests.helpers import ADDRESS, make_sellable_seller, make_sellable_variant
from seller.models import SellerDocument
from seller.tests.base import PrivateMediaMixin


def put(root, name, data=b'x' * 100):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as handle:
        handle.write(data)
    return path


class StorageBase(PrivateMediaMixin, MasterHostTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.master = self.make_master('store-master@example.com')
        self.profile = make_seller('store-seller@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.food = make_category('Food')
        make_seller_category(self.profile, self.food)

    def product(self, status=c.PRODUCT_DRAFT, title='Pickle', images=2):
        product = make_product(self.profile, self.food, status=status, title=title, with_image=False)
        rows = []
        for n in range(images):
            image = make_image(product, is_primary=(n == 0), sort_order=n)
            ProductImage.objects.filter(pk=image.pk).update(file=f'products/t/{product.pk}-{n}.png')
            image.refresh_from_db()
            put(self.public_root, image.file.name, b'p' * (100 + n))
            rows.append(image)
        return product, rows

    def document(self, status=SellerProfile.APPROVAL_APPROVED):
        doc_type = make_document_type('PAN')
        name = f'sellers/{self.profile.pk}/PAN/{uuid4().hex}.pdf'
        put(self.private_root, name, b'%PDF')
        return SellerDocument.objects.create(
            seller=self.profile, document_type=doc_type, file=name, original_filename='pan.pdf',
            content_type='application/pdf', size_bytes=4, file_sha256='0' * 64)

    def sign_in(self):
        sign_in_master(self.client, self.master)

    def audit(self, action):
        return AuditLog.objects.filter(action=action)


class PlanTests(StorageBase):
    def test_plan_is_a_dry_run(self):
        _, images = self.product(images=2)
        plan = storage.plan_delete([f'pi:{images[1].pk}'])
        self.assertEqual((plan.count, plan.bytes, plan.blocked), (1, 101, False))
        self.assertTrue(ProductImage.objects.filter(pk=images[1].pk).exists())
        self.assertTrue(os.path.exists(os.path.join(self.public_root, images[1].file.name)))
        self.assertEqual(self.audit(storage.AUDIT_DELETE).count(), 0)

    def test_the_only_photo_of_a_live_product_is_blocked_even_if_confirmed(self):
        _, images = self.product(status=c.PRODUCT_LIVE, images=1)
        result = storage.delete_media([f'pi:{images[0].pk}'], self.master, ['HAS_ORDERS', 'KYC'])
        self.assertTrue(result.refused)
        self.assertTrue(ProductImage.objects.filter(pk=images[0].pk).exists())
        # deleting all photos of a live product is blocked too
        _, two = self.product(status=c.PRODUCT_LIVE, title='Two', images=2)
        self.assertTrue(storage.plan_delete([f'pi:{i.pk}' for i in two]).blocked)
        self.assertFalse(storage.plan_delete([f'pi:{two[1].pk}']).blocked)

    def test_a_path_outside_the_roots_is_blocked_and_never_touched(self):
        _, images = self.product(images=2)
        outside = put(self.tmp_root, 'precious.txt')
        ProductImage.objects.filter(pk=images[1].pk).update(file='../precious.txt')
        plan = storage.plan_delete([f'pi:{images[1].pk}'])
        self.assertIn('OUTSIDE_ROOTS', [code for code, _ in plan.blocks])
        result = storage.delete_media([f'pi:{images[1].pk}'], self.master, [])
        self.assertTrue(result.refused)
        self.assertTrue(os.path.exists(outside))

    def test_symlink_leaf_is_not_followed(self):
        _, images = self.product(images=2)
        target = put(self.tmp_root, 'target.txt')
        path = os.path.join(self.public_root, images[1].file.name)
        os.remove(path)
        os.symlink(target, path)
        self.assertTrue(storage.plan_delete([f'pi:{images[1].pk}']).blocked)
        self.assertTrue(os.path.exists(target))

    def test_orders_and_kyc_need_their_extra_confirmation(self):
        customer = make_seller('buyer-x@example.com').user
        seller = make_sellable_seller('ordered@example.com')
        variant = make_sellable_variant(seller, self.food, title='Ordered')
        image = make_image(variant.product, is_primary=True)
        make_image(variant.product, sort_order=1)
        ProductImage.objects.filter(pk=image.pk).update(file='products/o/1.png')
        put(self.public_root, 'products/o/1.png')
        create_order(client_token=uuid4().hex, customer=customer, lines=[{'variant': variant, 'quantity': 1}],
                     shipping_address=ADDRESS, contact_phone='+919876543210', now=timezone.now())
        self.assertTrue(OrderItem.objects.exists())
        plan = storage.plan_delete([f'pi:{image.pk}'])
        self.assertEqual(plan.needed_acks, [storage.ACK_HAS_ORDERS])
        self.assertTrue(storage.delete_media([f'pi:{image.pk}'], self.master, []).refused)
        self.assertTrue(ProductImage.objects.filter(pk=image.pk).exists())
        self.assertFalse(storage.delete_media([f'pi:{image.pk}'], self.master, [storage.ACK_HAS_ORDERS]).refused)

    def test_kyc_of_an_approved_seller_needs_both_boxes(self):
        doc = self.document()
        plan = storage.plan_delete([f'kd:{doc.pk}'])
        self.assertEqual(plan.needed_acks, [storage.ACK_KYC, storage.ACK_KYC_ACTIVE_SELLER])
        self.assertTrue(storage.delete_media([f'kd:{doc.pk}'], self.master, [storage.ACK_KYC]).refused)
        self.assertTrue(SellerDocument.objects.filter(pk=doc.pk).exists())
        result = storage.delete_media([f'kd:{doc.pk}'], self.master, [storage.ACK_KYC, storage.ACK_KYC_ACTIVE_SELLER])
        self.assertEqual(result.deleted, 1)
        self.assertFalse(SellerDocument.objects.filter(pk=doc.pk).exists())

    def test_kyc_of_a_draft_seller_needs_only_the_kyc_box(self):
        SellerProfile.objects.filter(pk=self.profile.pk).update(approval_status=SellerProfile.APPROVAL_DRAFT)
        doc = self.document()
        self.assertEqual(storage.plan_delete([f'kd:{doc.pk}']).needed_acks, [storage.ACK_KYC])


class DeleteTests(StorageBase):
    def test_primary_is_promoted_and_the_file_goes_only_after_commit(self):
        _, images = self.product(images=3)
        path = os.path.join(self.public_root, images[0].file.name)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            result = storage.delete_media([f'pi:{images[0].pk}'], self.master, [])
            self.assertEqual(result.deleted, 1)
            self.assertTrue(os.path.exists(path), 'file must still exist before commit')
        for callback in callbacks:
            callback()
        self.assertFalse(os.path.exists(path))
        self.assertEqual(ProductImage.objects.get(is_primary=True).pk, images[1].pk)

    def test_a_disk_error_is_reported_not_raised(self):
        _, images = self.product(images=2)
        with mock.patch('master.storage.os.remove', side_effect=PermissionError('denied')):
            with self.captureOnCommitCallbacks(execute=True):
                result = storage.delete_media([f'pi:{images[1].pk}'], self.master, [])
        self.assertEqual(result.deleted, 1)
        self.assertEqual(len(result.disk_failures), 1)
        self.assertFalse(ProductImage.objects.filter(pk=images[1].pk).exists())
        self.assertIn(f'media:{images[1].file.name}', [o.key for o in storage.scan_orphan_files()])

    def test_deleting_twice_is_safe(self):
        _, images = self.product(images=2)
        key = f'pi:{images[1].pk}'
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media([key], self.master, [])
        with self.captureOnCommitCallbacks(execute=True):
            again = storage.delete_media([key], self.master, [])
        self.assertEqual((again.deleted, again.already_gone, again.refused), (0, 1, False))

    def test_already_missing_file_is_not_an_error(self):
        _, images = self.product(images=2)
        os.remove(os.path.join(self.public_root, images[1].file.name))
        with self.captureOnCommitCallbacks(execute=True):
            result = storage.delete_media([f'pi:{images[1].pk}'], self.master, [])
        self.assertEqual((result.deleted, result.disk_failures), (1, []))

    def test_one_audit_row_for_success_and_one_for_refusal(self):
        _, images = self.product(status=c.PRODUCT_LIVE, images=2)
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media([f'pi:{images[1].pk}'], self.master, [])
        self.assertEqual(self.audit(storage.AUDIT_DELETE).count(), 1)
        row = self.audit(storage.AUDIT_DELETE).get()
        self.assertEqual((row.actor, row.after['outcome'], row.after['count']), (self.master, 'ok', 1))
        storage.delete_media([f'pi:{images[0].pk}'], self.master, [])      # now the only photo of a live product
        self.assertEqual(self.audit(storage.AUDIT_DELETE).filter(after__outcome='refused').count(), 1)

    def test_nothing_but_media_is_deleted(self):
        product, images = self.product(images=2)
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media([f'pi:{images[1].pk}'], self.master, [])
        product.refresh_from_db()
        self.profile.refresh_from_db()


class OrphanTests(StorageBase):
    def test_scan_finds_strays_and_never_referenced_files_or_dotfiles(self):
        _, images = self.product(images=1)
        put(self.public_root, 'products/stray.png')
        put(self.public_root, '.hidden')
        put(self.private_root, 'sellers/9/old.pdf')
        keys = {o.key for o in storage.scan_orphan_files()}
        self.assertEqual(keys, {'media:products/stray.png', 'private:sellers/9/old.pdf'})

    def test_scan_does_not_follow_symlinks_out_of_the_roots(self):
        outside = os.path.join(self.tmp_root, 'elsewhere')
        put(outside, 'secret.txt')
        os.makedirs(self.public_root, exist_ok=True)
        os.symlink(outside, os.path.join(self.public_root, 'link'))
        self.assertEqual(storage.scan_orphan_files(), [])

    def test_delete_orphans_revalidates(self):
        _, images = self.product(images=1)
        stray = put(self.public_root, 'products/stray.png')
        outside = put(self.tmp_root, 'keep.txt')
        referenced = f'media:{images[0].file.name}'
        done = storage.delete_orphan_files(
            ['media:products/stray.png', referenced, 'media:../keep.txt', 'bogus:x'], self.master)
        self.assertEqual(done['deleted'], 1)
        self.assertEqual(len(done['skipped']), 3)
        self.assertFalse(os.path.exists(stray))
        self.assertTrue(os.path.exists(outside))
        self.assertTrue(os.path.exists(os.path.join(self.public_root, images[0].file.name)))
        self.assertEqual(self.audit(storage.AUDIT_ORPHAN_DELETE).count(), 1)


class ScreenTests(StorageBase):
    def setUp(self):
        super().setUp()
        self.sign_in()

    def test_non_master_cannot_see_or_post_anything(self):
        self.client.logout()
        self.client.cookies.clear()
        _, images = self.product(images=2)
        for path in ('/storage/', '/storage/files/', '/storage/orphans/'):
            self.assertIn(self.master_get(path).status_code, (302, 403), path)
        for path in ('/storage/delete/preview/', '/storage/delete/confirm/', '/storage/orphans/'):
            response = self.master_post(path, {'selected': [f'pi:{images[1].pk}'], 'confirm_text': 'DELETE'})
            self.assertIn(response.status_code, (302, 403), path)
        self.assertTrue(ProductImage.objects.filter(pk=images[1].pk).exists())
        user = self.make_user('plain@example.com')
        self.client.force_login(user)
        self.assertIn(self.master_get('/storage/files/').status_code, (302, 403))

    def test_pages_render_and_get_never_deletes(self):
        _, images = self.product(images=2)
        self.document()
        for path in ('/storage/', '/storage/files/', '/storage/orphans/'):
            self.assertEqual(self.master_get(path).status_code, 200, path)
        self.assertEqual(self.master_get('/storage/delete/preview/').status_code, 405)
        self.assertEqual(ProductImage.objects.count(), 2)
        self.assertContains(self.master_get('/storage/'), 'Storage')

    def test_table_filters_and_search(self):
        self.product(title='Alpha Pickle', images=1)
        self.document()
        page = self.master_get('/storage/files/', {'kind': 'kyc_document'})
        self.assertContains(page, 'pan.pdf')
        self.assertNotContains(page, 'Alpha Pickle')
        self.assertContains(self.master_get('/storage/files/', {'q': 'alpha'}), 'Alpha Pickle')
        self.assertNotContains(self.master_get('/storage/files/', {'q': 'zzz'}), 'Alpha Pickle')

    def test_preview_does_not_delete_and_confirm_needs_the_word(self):
        _, images = self.product(images=2)
        key = f'pi:{images[1].pk}'
        preview = self.master_post('/storage/delete/preview/', {'selected': [key]})
        self.assertContains(preview, '1 files')
        self.assertTrue(ProductImage.objects.filter(pk=images[1].pk).exists())
        wrong = self.master_post('/storage/delete/confirm/', {'keys': key, 'confirm_text': 'delete me'})
        self.assertTrue(ProductImage.objects.filter(pk=images[1].pk).exists())
        self.assertEqual(self.audit(storage.AUDIT_DELETE).filter(after__outcome='refused').count(), 1)
        with self.captureOnCommitCallbacks(execute=True):
            ok = self.master_post('/storage/delete/confirm/', {'keys': key, 'confirm_text': 'DELETE'}, follow=True)
        self.assertContains(ok, 'Deleted 1 files')
        self.assertFalse(ProductImage.objects.filter(pk=images[1].pk).exists())
        self.assertFalse(os.path.exists(os.path.join(self.public_root, images[1].file.name)))

    def test_confirm_without_a_required_box_refuses(self):
        doc = self.document()
        key = f'kd:{doc.pk}'
        self.master_post('/storage/delete/confirm/', {'keys': key, 'confirm_text': 'DELETE'})
        self.assertTrue(SellerDocument.objects.filter(pk=doc.pk).exists())

    def test_select_all_matching_is_resolved_on_the_server(self):
        _, images = self.product(images=2)
        response = self.master_post('/storage/delete/preview/', {'select_all_matching': '1', 'kind': 'product_image'})
        self.assertContains(response, '2 files')

    def test_kyc_rows_link_to_the_authenticated_view_not_media(self):
        doc = self.document()
        page = self.master_get('/storage/files/')
        self.assertContains(page, f'/documents/{doc.pk}/file/')
        self.assertNotContains(page, f'/media/{doc.file.name}')

    def test_orphans_screen_deletes_selected(self):
        stray = put(self.public_root, 'products/stray.png')
        self.assertContains(self.master_get('/storage/orphans/'), 'products/stray.png')
        self.master_post('/storage/orphans/', {'selected': ['media:products/stray.png']})
        self.assertTrue(os.path.exists(stray), 'needs DELETE typed')
        self.master_post('/storage/orphans/', {'selected': ['media:products/stray.png'], 'confirm_text': 'DELETE'})
        self.assertFalse(os.path.exists(stray))

    def test_table_stats_only_the_visible_page(self):
        for n in range(60):
            product, _ = self.product(title=f'P{n}', images=1)
        storage.disk_index(refresh=True)
        with mock.patch('master.storage._stat', wraps=storage._stat) as stat:
            response = self.master_get('/storage/files/')
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(stat.call_count, storage_views_per_page())
        with mock.patch('master.storage.disk_index', wraps=storage.disk_index) as walk, \
                mock.patch('master.storage._walk') as scanner:
            self.master_get('/storage/files/')
            scanner.assert_not_called()


def storage_views_per_page():
    from master.storage_views import PER_PAGE
    return PER_PAGE
