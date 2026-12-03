"""Permanent delete from the admin: everything of the seller goes, the person is told, and records with orders are kept."""
from django.core import mail
from django.test import Client

from accounts.models import SellerProfile, User
from accounts.purge import blocked_reason, purge
from accounts.tests.base import HostTestCase, host_header
from accounts.tests.helpers import make_seller, sign_in_master
from accounts.tests.test_master_session_cookie import master_user
from catalogue.models import Product
from catalogue.tests.helpers import make_category, make_product


class PurgeTests(HostTestCase):
    def setUp(self):
        super().setUp()
        self.master = master_user('purge-master@example.com')
        self.profile = make_seller('purge-seller@example.com', status=SellerProfile.APPROVAL_APPROVED)
        self.profile.user.first_name = 'Sunita'
        self.profile.user.save()
        self.category = make_category('Food')
        self.product = make_product(self.profile, self.category)

    def test_deleting_a_user_removes_the_seller_and_their_products_and_emails_them(self):
        user_pk = self.profile.user_id
        with self.captureOnCommitCallbacks(execute=True):
            purge(self.profile.user, actor=self.master)
        self.assertFalse(User.objects.filter(pk=user_pk).exists())
        self.assertFalse(SellerProfile.objects.filter(pk=self.profile.pk).exists())
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())
        message = mail.outbox[-1]
        self.assertEqual(message.to, ['purge-seller@example.com'])
        self.assertIn('deleted', message.subject)
        self.assertIn('permanently removed', message.alternatives[0][0])

    def test_deleting_a_product_tells_the_seller(self):
        purge(self.product, actor=self.master)
        self.assertFalse(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(mail.outbox[-1].to, ['purge-seller@example.com'])

    def test_staff_and_yourself_cannot_be_deleted(self):
        self.assertIn('Staff', blocked_reason(self.master, actor=make_seller('purge-other@example.com').user))
        self.assertIn('signed in', blocked_reason(self.master, actor=self.master))

    def test_the_admin_delete_page_asks_first_and_then_deletes(self):
        client = Client()
        sign_in_master(client, self.master)
        url = f'/admin/accounts/user/{self.profile.user_id}/delete/'
        page = client.get(url, HTTP_HOST=host_header('master'))
        self.assertContains(page, 'Delete permanently')
        self.assertTrue(User.objects.filter(pk=self.profile.user_id).exists())
        client.post(url, {'purge_confirm': 'yes'}, HTTP_HOST=host_header('master'))
        self.assertFalse(User.objects.filter(pk=self.profile.user_id).exists())
