import datetime
import os

from django.utils import timezone

from accounts.models import SellerProfile, StaffProfile
from accounts.tests.helpers import make_seller
from audit.models import AuditLog
from catalogue.tests.helpers import make_category, make_document_type, make_seller_category
from accounts.tests.helpers import sign_in_master
from master.tests.base import MasterHostTestCase
from seller.models import SellerDocument
from seller.tests.base import PrivateMediaMixin

PDF = b'%PDF-1.4\n%secret scan content\n'


class DocumentStreamTests(PrivateMediaMixin, MasterHostTestCase):
    def setUp(self):
        super().setUp()
        self.profile = make_seller('stream-seller@example.com', status=SellerProfile.APPROVAL_UNDER_REVIEW)
        category = make_category('Food')
        self.seller_category = make_seller_category(self.profile, category)
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        stored_name = f'sellers/{self.profile.pk}/FSSAI_LICENCE/abc123.pdf'
        absolute = os.path.join(self.private_root, stored_name)
        os.makedirs(os.path.dirname(absolute), exist_ok=True)
        with open(absolute, 'wb') as handle:
            handle.write(PDF)
        self.document = SellerDocument.objects.create(
            seller=self.profile,
            document_type=self.fssai,
            seller_category=self.seller_category,
            file=stored_name,
            original_filename='MY-PRIVATE-LICENCE.pdf',
            content_type='application/pdf',
            size_bytes=len(PDF),
            file_sha256='0' * 64,
            status=SellerDocument.UPLOADED,
            expires_on=timezone.localdate() + datetime.timedelta(days=90),
        )
        self.master = self.make_master('stream-master@example.com')
        self.url = f'/documents/{self.document.pk}/file/'

    def test_master_gets_the_bytes_with_safe_headers(self):
        sign_in_master(self.client, self.master)
        response = self.master_get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), PDF)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_filename_is_generated_never_the_stored_or_uploaded_name(self):
        sign_in_master(self.client, self.master)
        response = self.master_get(self.url)
        disposition = response['Content-Disposition']
        self.assertIn(f'GF-FSSAI_LICENCE-{self.document.pk}.pdf', disposition)
        self.assertNotIn('MY-PRIVATE-LICENCE', disposition)
        self.assertNotIn('abc123', disposition)

    def test_every_view_is_audited(self):
        sign_in_master(self.client, self.master)
        self.master_get(self.url)
        row = AuditLog.objects.get(action='SELLER_DOCUMENT_VIEWED')
        self.assertEqual(row.target_id, str(self.document.pk))
        self.assertEqual(row.actor, self.master)

    def test_no_public_url_is_exposed(self):
        self.assertRaises(NotImplementedError, lambda: self.document.file.url)

    def test_seller_cannot_stream_their_own_document(self):
        self.client.force_login(self.profile.user)
        response = self.master_get(self.url)
        self.assertEqual(response.status_code, 302)      # a non-master session is not read on the master host
        self.assertIn('/login/', response.url)
        self.assertFalse(AuditLog.objects.filter(action='SELLER_DOCUMENT_VIEWED').exists())

    def test_anonymous_is_redirected_and_no_bytes_leave(self):
        response = self.master_get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('PDF', response.content.decode('latin-1'))

    def test_missing_file_is_404_not_a_crash(self):
        os.remove(os.path.join(self.private_root, self.document.file.name))
        sign_in_master(self.client, self.master)
        self.assertEqual(self.master_get(self.url).status_code, 404)

    def test_support_agent_cannot_stream(self):
        agent = self.make_user('stream-agent@example.com')
        StaffProfile.objects.create(user=agent, role=StaffProfile.SUPPORT_AGENT)
        self.client.force_login(agent)
        self.assertEqual(self.master_get(self.url).status_code, 302)      # not read on the master host: sent to log in
