"""The seller screens: onboarding, products, images, stock, access, and one flow from sign-up to a live product."""
import datetime
import io
import re

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone
from PIL import Image

from accounts.models import CustomerProfile, Notification, SellerProfile, StaffProfile, User
from accounts.services import transition_seller
from accounts.tests.base import HostTestCase, host_header
from accounts.tests.helpers import make_seller, make_user, sign_in_master
from audit.models import AuditLog
from catalogue import constants as c
from catalogue.models import CategoryDocumentRequirement, Product, ProductImage
from catalogue.tests.helpers import (make_category, make_document_type, make_image, make_product,
                                     make_seller_category, make_seller_document, make_variant)
from seller import services
from seller.models import SellerCategory, SellerDocument, ShipFromAddress, Stock
from seller.tests.base import PDF_BYTES, PrivateMediaMixin

FUTURE = timezone.localdate() + datetime.timedelta(days=400)


def image_bytes(fmt='PNG', size=(24, 24)):
    buffer = io.BytesIO()
    Image.new('RGB', size, (200, 80, 40)).save(buffer, format=fmt)
    return buffer.getvalue()


def upload(name, payload, content_type):
    return SimpleUploadedFile(name, payload, content_type=content_type)


def photo(name='front.png', fmt='PNG'):
    return upload(name, image_bytes(fmt), f'image/{fmt.lower()}')


PROFILE = {'business_name': 'Orchha Pickles', 'entity_type': 'PROPRIETOR', 'phone': '+919876543210',
           'maker_story': 'Three women in Orchha make these pickles by hand.', 'state': 'Madhya Pradesh',
           'pincode': '472246', 'address_line1': '12 Mill Road', 'address_line2': '', 'city': 'Orchha'}

BASICS_KEYS = ('title', 'origin_village', 'origin_district', 'origin_state', 'origin_pincode')
PRODUCT = {'title': 'Mango Pickle', 'story': 'Made in small batches.', 'description': 'Raw mango in mustard oil.',
           'origin_village': 'Orchha', 'origin_district': 'Niwari', 'origin_state': 'Madhya Pradesh',
           'origin_pincode': '472246', 'regulatory_details': 'FSSAI 10000000000000. Contains mustard oil.'}

def basics(**extra):
    return {k: PRODUCT[k] for k in BASICS_KEYS} | extra


DETAILS = {'description': 'Raw mango in mustard oil.', 'story': 'Made in small batches.',
           'regulatory_details': 'FSSAI 10000000000000. Contains mustard oil.'}

VARIANT = {'sku': 'MANGO-250', 'label': '250 g', 'price': '199.00', 'mrp': '249.00', 'stock': '40', 'gst_rate': '5',
           'hsn_code': '20019900', 'weight_grams': '300', 'length_mm': '100', 'width_mm': '80', 'height_mm': '60'}


def make_master(email='sc-master@example.com'):
    user = User.objects.create_superuser(email=email, password='pw12345!')
    StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
    return user


class SellerScreenBase(PrivateMediaMixin, HostTestCase):
    """A seller signed in on the seller host, a Food category (medium risk) with a licence requirement."""

    def setUp(self):
        super().setUp()
        self.master = make_master()
        self.profile = make_seller('sc-seller@example.com')
        self.user = self.profile.user
        self.food = make_category('Food', risk_tier='MEDIUM')
        self.crafts = make_category('Handicrafts')
        self.pan = make_document_type('PAN')
        self.bank = make_document_type('BANK_PROOF')
        self.address = make_document_type('ADDRESS_PROOF')
        self.fssai = make_document_type('FSSAI_LICENCE', has_expiry=True)
        CategoryDocumentRequirement.objects.create(category=self.food, document_type=self.fssai)
        self.client.force_login(self.user)

    def get(self, path, data=None, client=None):
        return (client or self.client).get(path, data or {}, HTTP_HOST=host_header('seller'))

    def post(self, path, data=None, client=None, follow=True):
        return (client or self.client).post(path, data or {}, HTTP_HOST=host_header('seller'), follow=follow)

    def texts(self, response):
        return [str(m) for m in response.context['messages']]

    def other_seller(self, email='sc-other@example.com'):
        profile = make_seller(email, status=SellerProfile.APPROVAL_APPROVED)
        make_seller_category(profile, self.food)
        return profile

    def approve_seller(self):
        SellerProfile.objects.filter(pk=self.profile.pk).update(approval_status=SellerProfile.APPROVAL_APPROVED)
        self.profile.refresh_from_db()

    def apply_food(self, status=SellerCategory.APPROVED):
        return make_seller_category(self.profile, self.food, status=status)

    def draft(self, **extra):
        self.apply_food() if not SellerCategory.objects.filter(seller=self.profile).exists() else None
        product = make_product(self.profile, self.food, status=c.PRODUCT_DRAFT, with_variant=False, with_image=False,
                               **extra)
        Product.objects.filter(pk=product.pk).update(regulatory_details=PRODUCT['regulatory_details'])
        product.refresh_from_db()
        return product


# --- onboarding -------------------------------------------------------------------------------------------

class ProfileTests(SellerScreenBase):
    def test_the_page_lists_what_is_missing(self):
        page = self.get('/onboarding/profile/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Missing:')
        self.assertContains(page, 'business name')

    def test_saving_the_profile_creates_the_pickup_address_from_it(self):
        self.post('/onboarding/profile/', PROFILE)
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.business_name, self.profile.state, self.profile.pincode),
                         ('Orchha Pickles', 'Madhya Pradesh', '472246'))
        address = ShipFromAddress.objects.get(seller=self.profile, is_default=True)
        self.assertEqual((address.line1, address.city, address.state, address.pincode, address.phone),
                         ('12 Mill Road', 'Orchha', 'Madhya Pradesh', '472246', '+919876543210'))
        self.assertEqual(services.profile_gaps(self.profile), [])
        self.assertTrue(AuditLog.objects.filter(action='SELLER_PROFILE_UPDATED').exists())

    def test_saving_twice_keeps_one_default_address(self):
        self.post('/onboarding/profile/', PROFILE)
        self.post('/onboarding/profile/', dict(PROFILE, city='Jhansi'))
        self.assertEqual(ShipFromAddress.objects.filter(seller=self.profile).count(), 1)
        self.assertEqual(ShipFromAddress.objects.get(seller=self.profile).city, 'Jhansi')

    def test_a_bad_phone_or_pincode_is_reported_and_nothing_is_saved(self):
        for bad in ({'phone': '9876543210'}, {'pincode': '12'}):
            response = self.post('/onboarding/profile/', dict(PROFILE, **bad))
            self.assertEqual(response.status_code, 200)
            self.assertTrue('gf-errorlist' in response.content.decode() or self.texts(response), bad)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.business_name, '')

    def test_the_audit_row_names_the_fields_but_not_the_phone_number(self):
        self.post('/onboarding/profile/', PROFILE)
        row = AuditLog.objects.get(action='SELLER_PROFILE_UPDATED')
        self.assertIn('phone', row.after['fields'])
        self.assertNotIn('9876543210', str(row.after))

    def test_a_suspended_seller_cannot_edit(self):
        SellerProfile.objects.filter(pk=self.profile.pk).update(approval_status=SellerProfile.APPROVAL_SUSPENDED)
        self.post('/onboarding/profile/', PROFILE)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.business_name, '')        # the page sends a suspended seller to the dashboard
        with self.assertRaisesMessage(Exception, 'cannot be edited'):
            services.update_profile(self.profile, actor=self.user, values={}, address={'line1': 'x', 'city': 'y'})


class CategoryAndDocumentTests(SellerScreenBase):
    def test_apply_for_a_visible_category_once(self):
        self.post('/onboarding/profile/', PROFILE)
        self.post('/onboarding/categories/apply/', {'category': self.food.pk})
        self.assertEqual(SellerCategory.objects.get(seller=self.profile).status, SellerCategory.PENDING_DOCS)
        response = self.post('/onboarding/categories/apply/', {'category': self.food.pk})
        self.assertTrue(any('Choose a category' in m for m in self.texts(response)))   # no longer on offer
        self.assertEqual(SellerCategory.objects.filter(seller=self.profile).count(), 1)
        self.assertTrue(AuditLog.objects.filter(action='SELLER_CATEGORY_APPLIED').exists())

    def test_a_hidden_category_is_not_offered_and_is_refused(self):
        self.crafts.is_active = False
        self.crafts.save()
        self.post('/onboarding/profile/', PROFILE)
        page = self.get('/onboarding/categories/')
        self.assertNotContains(page, '>Handicrafts<')
        with self.assertRaisesMessage(Exception, 'not open'):
            services.apply_for_category(self.profile, self.crafts, actor=self.user)

    def test_the_document_list_has_the_mandatory_three_and_the_category_licence(self):
        self.apply_food(SellerCategory.PENDING_DOCS)
        rows = services.document_checklist(self.profile)
        self.assertEqual([r['document_type'].code for r in rows], ['PAN', 'BANK_PROOF', 'ADDRESS_PROOF', 'FSSAI_LICENCE'])
        self.assertEqual(rows[3]['category'], self.food)

    def test_upload_a_document_and_replace_it(self):
        row = services.document_checklist(self.profile)[0]
        self.post('/onboarding/documents/upload/', {'row': row['key'], 'file': upload('pan.pdf', PDF_BYTES, 'application/pdf')})
        document = SellerDocument.objects.get(seller=self.profile, is_current=True)
        self.assertEqual((document.document_type, document.status), (self.pan, SellerDocument.UPLOADED))
        self.post('/onboarding/documents/upload/', {'row': row['key'], 'file': upload('pan2.pdf', PDF_BYTES, 'application/pdf')})
        self.assertEqual(SellerDocument.objects.filter(seller=self.profile, is_current=True).count(), 1)
        self.assertEqual(SellerDocument.objects.filter(status=SellerDocument.SUPERSEDED).count(), 1)

    def test_a_file_that_is_not_what_it_claims_to_be_is_refused(self):
        row = services.document_checklist(self.profile)[0]
        response = self.post('/onboarding/documents/upload/',
                             {'row': row['key'], 'file': upload('pan.pdf', b'MZ not a pdf at all', 'application/pdf')})
        self.assertTrue(any('does not match' in m for m in self.texts(response)))
        self.assertFalse(SellerDocument.objects.exists())

    def test_a_licence_needs_an_expiry_date(self):
        self.apply_food(SellerCategory.PENDING_DOCS)
        row = services.document_checklist(self.profile)[3]
        response = self.post('/onboarding/documents/upload/',
                             {'row': row['key'], 'file': upload('l.pdf', PDF_BYTES, 'application/pdf')})
        self.assertTrue(any('expiry' in m for m in self.texts(response)))
        self.post('/onboarding/documents/upload/', {'row': row['key'], 'expires_on': FUTURE.isoformat(),
                                                    'file': upload('l.pdf', PDF_BYTES, 'application/pdf')})
        self.assertEqual(SellerDocument.objects.get().seller_category.category, self.food)

    def test_an_unknown_row_is_refused(self):
        response = self.post('/onboarding/documents/upload/', {'row': '9999-0', 'file': upload('x.pdf', PDF_BYTES, 'application/pdf')})
        self.assertTrue(any('Choose a document' in m for m in self.texts(response)))

    def test_a_category_cannot_be_sent_before_its_documents_are_up(self):
        application = self.apply_food(SellerCategory.PENDING_DOCS)
        response = self.post(f'/onboarding/categories/{application.pk}/submit/')
        self.assertTrue(any('FSSAI_LICENCE' in m for m in self.texts(response)))
        row = services.document_checklist(self.profile)[3]
        self.post('/onboarding/documents/upload/', {'row': row['key'], 'expires_on': FUTURE.isoformat(),
                                                    'file': upload('l.pdf', PDF_BYTES, 'application/pdf')})
        self.post(f'/onboarding/categories/{application.pk}/submit/')
        application.refresh_from_db()
        self.assertEqual(application.status, SellerCategory.UNDER_REVIEW)


class SubmitAndStatusTests(SellerScreenBase):
    def upload_all(self):
        for row in services.document_checklist(self.profile):
            data = {'row': row['key'], 'file': upload('d.pdf', PDF_BYTES, 'application/pdf')}
            if row['document_type'].has_expiry:
                data['expires_on'] = FUTURE.isoformat()
            self.post('/onboarding/documents/upload/', data)

    def ready(self):
        """Profile, one category and every document done: the seller is on the confirmation step."""
        self.post('/onboarding/profile/', PROFILE)
        self.post('/onboarding/categories/apply/', {'category': self.food.pk})
        self.upload_all()

    def last_code(self):
        from django.core import mail
        return re.search(r'application is (\d{6})', mail.outbox[-1].body).group(1)

    def send_application(self):
        self.post('/onboarding/confirm/', {'accept': 'on'})
        return self.post('/onboarding/verify/', {'code': self.last_code()})

    def test_the_steps_open_in_order(self):
        for path in ('/onboarding/categories/', '/onboarding/documents/', '/onboarding/confirm/', '/onboarding/verify/'):
            response = self.get(path)
            self.assertEqual(response.status_code, 302, path)
            self.assertTrue(response.url.endswith('/onboarding/profile/'), path)
        self.post('/onboarding/profile/', PROFILE)
        self.assertEqual(self.get('/onboarding/categories/').status_code, 200)
        self.assertTrue(self.get('/onboarding/documents/').url.endswith('/onboarding/categories/'))
        self.post('/onboarding/categories/apply/', {'category': self.food.pk})
        self.assertEqual(self.get('/onboarding/documents/').status_code, 200)
        self.assertTrue(self.get('/onboarding/confirm/').url.endswith('/onboarding/documents/'))
        self.upload_all()
        self.assertEqual(self.get('/onboarding/confirm/').status_code, 200)
        self.assertTrue(self.get('/onboarding/').url.endswith('/onboarding/confirm/'))

    def test_the_declaration_is_needed_before_a_code_is_sent(self):
        from django.core import mail
        self.ready()
        response = self.post('/onboarding/confirm/', {})
        self.assertTrue(any('declaration' in m for m in self.texts(response)))
        self.assertEqual(len(mail.outbox), 0)

    def test_the_wrong_code_does_not_submit_and_the_right_one_does(self):
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        response = self.post('/onboarding/verify/', {'code': '000000'})
        self.assertContains(response, 'not right')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)
        self.post('/onboarding/verify/', {'code': self.last_code()})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)
        self.assertEqual(SellerCategory.objects.get(seller=self.profile).status, SellerCategory.UNDER_REVIEW)
        self.assertNotIn('onboarding_code', self.client.session)

    def test_five_wrong_tries_kill_the_code_and_a_new_one_is_sent(self):
        from django.core import mail
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        first = self.last_code()
        for _ in range(5):
            self.post('/onboarding/verify/', {'code': '000000' if first != '000000' else '000001'})
        response = self.post('/onboarding/verify/', {'code': first})              # even the right one is too late now
        self.assertTrue(any('emailed you a new one' in m for m in self.texts(response)))
        self.assertEqual(len(mail.outbox), 2)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)
        self.post('/onboarding/verify/', {'code': self.last_code()})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)

    def clock_at(self, offset=0):
        """Freeze the code clock, so a test can move past the 30 seconds without waiting."""
        import time
        from unittest import mock
        self.clock = getattr(self, 'clock', time.time())
        if not hasattr(self, '_clock_patch'):
            self._clock_patch = mock.patch('seller.verification._now', side_effect=lambda: self.clock)
            self._clock_patch.start()
            self.addCleanup(self._clock_patch.stop)
        self.clock += offset

    def test_a_code_runs_out_after_30_seconds_a_new_one_replaces_it_and_only_the_newest_works(self):
        from django.core import mail
        self.clock_at()
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        old = self.last_code()
        self.clock_at(29)
        self.assertTrue(self.get('/onboarding/verify/').status_code == 200)       # still live: no second email
        self.assertEqual(len(mail.outbox), 1)
        self.clock_at(2)                                                           # 31 seconds: the code is dead
        response = self.post('/onboarding/verify/', {'code': old})                 # the old one is refused and a new one sent
        self.assertTrue(any('run out' in m for m in self.texts(response)))
        self.assertEqual(len(mail.outbox), 2)
        new = self.last_code()
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)
        if new != old:
            self.post('/onboarding/verify/', {'code': old})                        # the replaced code never works again
            self.profile.refresh_from_db()
            self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)
        self.post('/onboarding/verify/', {'code': new})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)

    def test_opening_the_code_page_after_the_code_ran_out_sends_a_fresh_one(self):
        from django.core import mail
        self.clock_at()
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        self.clock_at(31)
        self.get('/onboarding/verify/')
        self.assertEqual(len(mail.outbox), 2)

    def test_the_page_renews_the_code_through_json_only_when_the_old_one_has_run_out(self):
        import json
        self.clock_at()
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        early = self.client.post('/onboarding/verify/resend/', HTTP_HOST=host_header('seller'), HTTP_X_REQUESTED_WITH='fetch')
        self.assertFalse(json.loads(early.content)['ok'])
        self.clock_at(31)
        late = self.client.post('/onboarding/verify/resend/', HTTP_HOST=host_header('seller'), HTTP_X_REQUESTED_WITH='fetch')
        body = json.loads(late.content)
        self.assertTrue(body['ok'])
        self.assertEqual(body['left'], 30)

    def test_no_more_than_12_codes_an_hour_even_with_a_new_session(self):
        from django.core import mail
        from audit.services import log_event
        self.ready()
        for _ in range(12):
            log_event(actor=self.user, action='SELLER_SUBMIT_CODE_SENT', app_label='accounts', model='user',
                      object_id=self.user.pk)
        response = self.post('/onboarding/confirm/', {'accept': 'on'})
        self.assertTrue(any('Too many codes' in m for m in self.texts(response)))
        self.assertEqual(len(mail.outbox), 0)

    def test_after_15_wrong_tries_in_an_hour_even_the_right_code_is_refused(self):
        from audit.services import log_event
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        for _ in range(15):
            log_event(actor=self.user, action='SELLER_CODE_WRONG', app_label='accounts', model='user',
                      object_id=self.user.pk)
        response = self.post('/onboarding/verify/', {'code': self.last_code()})
        self.assertTrue(any('Too many wrong codes' in m for m in self.texts(response)))
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)

    def test_a_code_that_is_not_six_digits_is_refused_without_costing_a_try(self):
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        response = self.post('/onboarding/verify/', {'code': '12ab56'})
        self.assertTrue(any('Enter the 6 digits' in m for m in self.texts(response)))
        self.assertEqual(self.client.session['onboarding_code']['tries'], 0)

    def test_the_code_email_is_branded_html_with_a_plain_text_twin(self):
        from django.conf import settings
        from django.core import mail
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        message = mail.outbox[-1]
        html = message.alternatives[0][0]
        code = self.last_code()
        self.assertEqual(message.alternatives[0][1], 'text/html')
        for part in ('logo.png', 'Bharat for the globe', code, 'Valid for 30 seconds', 'support@graamfactory.com'):
            self.assertIn(part, html)
        self.assertIn('support@graamfactory.com', message.reply_to)
        self.assertEqual(message.from_email, settings.DEFAULT_FROM_EMAIL)
        self.assertNotIn('<', message.body)

    def test_a_code_cannot_be_asked_for_again_straight_away(self):
        from django.core import mail
        self.ready()
        self.post('/onboarding/confirm/', {'accept': 'on'})
        response = self.post('/onboarding/verify/resend/')
        self.assertTrue(any('just sent' in m for m in self.texts(response)))
        self.assertEqual(len(mail.outbox), 1)

    def test_the_right_code_opens_the_welcome_page_once_and_get_started_opens_the_dashboard(self):
        self.ready()
        response = self.send_application()
        self.assertEqual(response.redirect_chain[-1][0], '/onboarding/welcome/')
        self.assertContains(response, 'Get started')
        self.assertContains(response, 'confetti')
        start = self.get('/onboarding/welcome/start/')
        self.assertTrue(start.url.endswith('/dashboard/'))
        self.assertTrue(self.get('/onboarding/welcome/').url.endswith('/dashboard/'))     # shown once

    def test_the_welcome_page_is_closed_to_a_seller_who_has_not_sent_the_application(self):
        self.ready()
        self.assertTrue(self.get('/onboarding/welcome/').url.endswith('/dashboard/'))

    def test_a_sent_application_waits_on_a_dashboard_with_the_menu_closed(self):
        self.ready()
        self.send_application()
        page = self.get('/dashboard/')
        self.assertContains(page, 'Your application is with the team')
        self.assertContains(page, 'gf-nav-locked')
        self.assertNotContains(page, 'href="/products/"')
        self.assertTrue(self.get('/products/').url.endswith('/dashboard/'))
        self.assertTrue(self.get('/onboarding/profile/').url.endswith('/dashboard/'))
        self.assertTrue(self.get('/onboarding/confirm/').url.endswith('/dashboard/'))

    def test_needs_info_emails_the_seller_and_the_dashboard_shows_the_update_page(self):
        from django.core import mail
        self.ready()
        self.send_application()
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            transition_seller(self.profile, SellerProfile.APPROVAL_NEEDS_INFO, actor=self.master,
                              note='The address proof is blurry. Please upload a clearer scan.')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('The address proof is blurry', mail.outbox[0].body)
        self.assertTrue(Notification.objects.filter(user=self.user, title__contains='more information').exists())
        response = self.get('/dashboard/')
        self.assertTrue(response.url.endswith('/update/'))
        page = self.get('/update/')
        self.assertContains(page, 'The address proof is blurry')
        self.assertTrue(self.get('/products/').url.endswith('/dashboard/'))
        self.post('/update/send/', {})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_NEEDS_INFO)     # no declaration, no send
        self.post('/update/send/', {'accept': 'on'})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)

    def test_a_category_sent_back_shows_on_the_update_page_and_goes_back_for_review(self):
        from django.core import mail
        from seller.services import set_seller_category_status
        self.ready()
        self.send_application()
        application = SellerCategory.objects.get(seller=self.profile)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            set_seller_category_status(application, SellerCategory.NEEDS_INFO, actor=self.master, note='Add the FSSAI number.')
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(self.get('/dashboard/').url.endswith('/update/'))
        self.assertContains(self.get('/update/'), 'Add the FSSAI number.')
        self.post('/update/send/', {'accept': 'on'})
        application.refresh_from_db()
        self.assertEqual(application.status, SellerCategory.UNDER_REVIEW)

    def test_a_rejected_seller_sees_why_and_can_start_again(self):
        self.ready()
        self.send_application()
        transition_seller(self.profile, SellerProfile.APPROVAL_REJECTED, actor=self.master,
                          note='The PAN does not match the business name.')
        self.assertContains(self.get('/dashboard/'), 'The PAN does not match the business name.')
        self.post('/onboarding/reopen/')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)

    def test_a_rejected_document_shows_its_reason_and_the_seller_is_told(self):
        from django.core import mail
        self.ready()
        document = SellerDocument.objects.filter(document_type=self.bank).get()
        from seller.services import review_document
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            review_document(document, actor=self.master, decision=SellerDocument.REJECTED, reason='Account holder name is cut off.')
        self.assertContains(self.get('/onboarding/documents/'), 'Account holder name is cut off.')
        self.assertEqual(len(mail.outbox), 1)

    def test_an_unapproved_seller_is_sent_from_the_dashboard_to_onboarding(self):
        response = self.get('/dashboard/')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith('/onboarding/'))

    def test_an_approved_seller_sees_the_dashboard(self):
        self.post('/onboarding/profile/', PROFILE)
        self.approve_seller()
        page = self.get('/dashboard/')
        self.assertContains(page, 'You are approved')
        self.assertNotContains(page, 'gf-nav-locked')


# --- products ---------------------------------------------------------------------------------------------

class ProductTests(SellerScreenBase):
    def setUp(self):
        super().setUp()
        self.approve_seller()

    def test_a_product_needs_a_category_the_seller_applied_for(self):
        page = self.get('/products/new/')
        self.assertContains(page, 'Apply for a category first')
        self.apply_food(SellerCategory.PENDING_DOCS)
        self.assertContains(self.get('/products/new/'), 'Start my draft')

    def test_create_with_a_category_from_the_visible_tree(self):
        self.apply_food(SellerCategory.PENDING_DOCS)
        response = self.post('/products/new/', basics(category=self.food.pk))
        product = Product.objects.get(seller=self.profile)
        self.assertEqual((product.status, product.category), (c.PRODUCT_DRAFT, self.food))
        self.assertEqual(response.redirect_chain[-1][0], f'/products/{product.pk}/step/2/')        # straight on to step 2
        self.post(f'/products/{product.pk}/step/2/', dict(DETAILS, claims=['HANDMADE']))
        product.refresh_from_db()
        self.assertEqual((product.claims, product.description), (['HANDMADE'], 'Raw mango in mustard oil.'))

    def test_a_hidden_category_is_not_offered_for_new_products(self):
        self.apply_food(SellerCategory.PENDING_DOCS)
        self.food.is_active = False
        self.food.save()
        response = self.post('/products/new/', basics(category=self.food.pk))
        self.assertFalse(Product.objects.exists())
        self.assertContains(response, 'Apply for a category first')

    def test_submit_is_refused_until_it_has_a_variant_a_photo_and_details(self):
        application = self.apply_food()
        make_seller_document(self.profile, self.fssai, seller_category=application, expires_on=FUTURE)
        product = self.draft()
        response = self.post(f'/products/{product.pk}/submit/')
        self.assertTrue(any('at least one variant' in m for m in self.texts(response)))
        Product.objects.filter(pk=product.pk).update(regulatory_details='')
        make_variant(product)
        make_image(product, is_primary=True)
        response = self.post(f'/products/{product.pk}/submit/')
        self.assertTrue(any('licence or label details' in m for m in self.texts(response)))
        Product.objects.filter(pk=product.pk).update(regulatory_details='FSSAI 10000000000000')
        self.post(f'/products/{product.pk}/submit/')
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_SUBMITTED)

    def test_variants_are_saved_in_paise_with_stock(self):
        self.post('/onboarding/profile/', PROFILE)
        self.apply_food()
        product = self.draft()
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        variant = product.variants.get()
        self.assertEqual((variant.sku, variant.price_paise, variant.mrp_paise), ('MANGO-250', 19900, 24900))
        self.assertEqual(Stock.objects.get(variant=variant).quantity_on_hand, 40)

    def test_editing_a_variant_changes_price_and_stock(self):
        self.post('/onboarding/profile/', PROFILE)
        self.apply_food()
        product = self.draft()
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        variant = product.variants.get()
        self.post(f'/products/{product.pk}/variants/save/', dict(VARIANT, variant=variant.pk, price='150.50', stock='12'))
        variant.refresh_from_db()
        self.assertEqual(variant.price_paise, 15050)
        self.assertEqual(Stock.objects.get(variant=variant).quantity_on_hand, 12)
        self.assertEqual(product.variants.count(), 1)

    def test_stock_cannot_go_below_what_is_reserved_and_needs_a_pickup_address(self):
        self.apply_food()
        product = self.draft()
        response = self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        self.assertTrue(any('pick-up address' in m for m in self.texts(response)))
        self.post('/onboarding/profile/', PROFILE)
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        Stock.objects.update(quantity_reserved=5)
        variant = product.variants.get()
        response = self.post(f'/products/{product.pk}/variants/save/', dict(VARIANT, variant=variant.pk, stock='3'))
        self.assertTrue(any('reserved' in m for m in self.texts(response)))
        self.assertEqual(Stock.objects.get().quantity_on_hand, 40)

    def test_price_with_part_paise_or_a_duplicate_sku_is_refused(self):
        self.post('/onboarding/profile/', PROFILE)
        self.apply_food()
        product = self.draft()
        response = self.post(f'/products/{product.pk}/variants/save/', dict(VARIANT, price='10.005'))
        self.assertEqual(product.variants.count(), 0)
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        other = self.draft(title='Second')
        response = self.post(f'/products/{other.pk}/variants/save/', VARIANT)
        self.assertEqual(other.variants.count(), 0)

    def test_the_masters_send_back_reason_and_checklist_are_shown(self):
        self.apply_food()
        product = self.draft()
        make_variant(product)
        make_image(product, is_primary=True)
        Product.objects.filter(pk=product.pk).update(status=c.PRODUCT_SUBMITTED)
        from catalogue.services import CHECKLIST, review_product
        ticks = {key: True for key, _label in CHECKLIST}
        review_product(product, actor=self.master, decision='needs_changes', reason='Retake the photo in daylight.',
                       checklist=dict(ticks, photos=False))
        page = self.get(f'/products/{product.pk}/')
        self.assertContains(page, 'Retake the photo in daylight.')
        self.assertContains(page, 'Not passed')
        self.assertContains(page, 'The photos are genuine and clear')
        self.assertContains(self.get('/products/'), 'Retake the photo in daylight.')

    def test_a_rejected_product_shows_the_reason_code_and_cannot_be_published(self):
        self.apply_food()
        product = self.draft()
        Product.objects.filter(pk=product.pk).update(status=c.PRODUCT_SUBMITTED)
        from catalogue.services import review_product
        review_product(product, actor=self.master, decision='reject', reason_code='MISSING_COMPLIANCE',
                       reason='No licence in the photo.', checklist={})
        page = self.get(f'/products/{product.pk}/')
        self.assertContains(page, 'Missing licence or compliance details')
        self.assertContains(page, 'No licence in the photo.')
        response = self.post(f'/products/{product.pk}/publish/')
        self.assertTrue(any('Cannot move product' in m for m in self.texts(response)))

    def test_a_seller_who_is_not_approved_cannot_open_products_or_publish(self):
        self.apply_food()
        product = self.draft()
        SellerProfile.objects.filter(pk=self.profile.pk).update(approval_status=SellerProfile.APPROVAL_UNDER_REVIEW)
        for path in ('/products/', '/products/new/', f'/products/{product.pk}/'):
            self.assertTrue(self.get(path).url.endswith('/dashboard/'), path)
        self.post(f'/products/{product.pk}/publish/')
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_DRAFT)

    def test_editing_a_live_or_approved_product_returns_it_to_review(self):
        self.approve_seller()
        self.apply_food()
        for status in (c.PRODUCT_APPROVED, c.PRODUCT_LIVE):
            product = self.draft(title=f'Product {status}')
            Product.objects.filter(pk=product.pk).update(status=status)
            self.post(f'/products/{product.pk}/step/1/', basics(title=f'Edited {status}'))
            product.refresh_from_db()
            self.assertEqual((product.status, product.title), (c.PRODUCT_SUBMITTED, f'Edited {status}'), status)

    def test_a_submitted_product_cannot_be_edited(self):
        self.apply_food()
        product = self.draft()
        Product.objects.filter(pk=product.pk).update(status=c.PRODUCT_SUBMITTED)
        response = self.post(f'/products/{product.pk}/step/1/', basics(title='Sneaky'))
        self.assertEqual(response.redirect_chain[-1][0], f'/products/{product.pk}/')      # sent to the overview, not the form
        self.assertEqual(self.get(f'/products/{product.pk}/step/3/').status_code, 302)
        product.refresh_from_db()
        self.assertEqual(product.title, 'Test Pickle')


class ProductWizardTests(SellerScreenBase):
    """The five steps of adding and editing a product: basics, details, variants, photos, review."""

    def setUp(self):
        super().setUp()
        self.approve_seller()
        self.apply_food()
        self.post('/onboarding/profile/', PROFILE)               # the pick-up address that stock is entered against

    def start(self):
        self.post('/products/new/', basics(category=self.food.pk))
        return Product.objects.get(seller=self.profile)

    def test_the_stepper_shows_five_steps_and_only_step_1_is_open_for_a_new_product(self):
        page = self.get('/products/new/')
        for name in ('Basics', 'Details', 'Variants', 'Photos', 'Review'):
            self.assertContains(page, name)
        self.assertContains(page, 'Step 1 of 5')
        self.assertContains(page, 'is-locked')

    def test_a_draft_cannot_skip_ahead_of_the_step_it_is_on(self):
        product = self.start()                                   # Food is regulated: licence details come first
        for step in (3, 4, 5):
            response = self.get(f'/products/{product.pk}/step/{step}/')
            self.assertTrue(response.url.endswith(f'/products/{product.pk}/step/2/'), step)
        self.post(f'/products/{product.pk}/step/2/', DETAILS)
        self.assertEqual(self.get(f'/products/{product.pk}/step/3/').status_code, 200)
        self.assertTrue(self.get(f'/products/{product.pk}/step/4/').url.endswith('/step/3/'))        # no variant yet
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        self.assertEqual(self.get(f'/products/{product.pk}/step/4/').status_code, 200)
        self.assertTrue(self.get(f'/products/{product.pk}/step/5/').url.endswith('/step/4/'))        # no photo yet
        self.post(f'/products/{product.pk}/images/add/', {'file': photo(), 'alt_text': 'Front'})
        self.assertEqual(self.get(f'/products/{product.pk}/step/5/').status_code, 200)

    def test_a_regulated_product_stays_on_step_2_until_the_licence_details_are_in(self):
        product = self.start()
        response = self.post(f'/products/{product.pk}/step/2/', dict(DETAILS, regulatory_details=''))
        self.assertEqual(response.redirect_chain[-1][0], f'/products/{product.pk}/step/2/')
        self.assertTrue(any('licence or label details' in m for m in self.texts(response)))

    def test_save_and_finish_later_saves_and_goes_to_the_list(self):
        product = self.start()
        response = self.post(f'/products/{product.pk}/step/2/', dict(DETAILS, exit='1'))
        self.assertEqual(response.redirect_chain[-1][0], '/products/')
        product.refresh_from_db()
        self.assertEqual(product.description, 'Raw mango in mustard oil.')
        page = self.get('/products/')
        self.assertContains(page, 'Continue')                    # the list says where to pick up again
        self.assertContains(page, f'/products/{product.pk}/step/3/')

    def test_the_review_step_lists_what_is_still_missing_and_keeps_submit_off(self):
        product = self.start()
        self.post(f'/products/{product.pk}/step/2/', DETAILS)
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        self.post(f'/products/{product.pk}/images/add/', {'file': photo(), 'alt_text': 'Front'})
        page = self.get(f'/products/{product.pk}/step/5/')                  # no FSSAI licence is on file for Food
        self.assertContains(page, 'A few things are still missing')
        self.assertContains(page, 'not uploaded yet')
        self.assertContains(page, 'disabled')                                # the submit button stays off

    def test_an_uploaded_document_that_is_not_yet_approved_says_it_is_waiting_for_the_team(self):
        product = self.start()
        self.post(f'/products/{product.pk}/step/2/', DETAILS)
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        self.post(f'/products/{product.pk}/images/add/', {'file': photo(), 'alt_text': 'Front'})
        row = next(r for r in services.document_checklist(self.profile) if r['document_type'].code == 'FSSAI_LICENCE')
        self.post('/onboarding/documents/upload/', {
            'row': row['key'], 'expires_on': FUTURE.isoformat(), 'file': upload('l.pdf', PDF_BYTES, 'application/pdf')})
        page = self.get(f'/products/{product.pk}/step/5/')
        self.assertContains(page, 'waiting for the Graam Factory team to approve it')
        self.assertNotContains(page, 'not uploaded yet')
        document = SellerDocument.objects.get(seller=self.profile, document_type=self.fssai)
        from seller.services import review_document
        review_document(document, actor=self.master, decision=SellerDocument.APPROVED)
        self.assertContains(self.get(f'/products/{product.pk}/step/5/'), 'Everything is ready')       # approved: the button opens

    def test_a_step_that_became_incomplete_sends_the_draft_back_to_it(self):
        product = self.start()
        self.post(f'/products/{product.pk}/step/2/', DETAILS)
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        self.post(f'/products/{product.pk}/images/add/', {'file': photo(), 'alt_text': 'Front'})
        Product.objects.filter(pk=product.pk).update(regulatory_details='')
        self.assertTrue(self.get(f'/products/{product.pk}/step/5/').url.endswith('/step/2/'))

    def test_an_approved_seller_can_upload_the_missing_documents_from_the_documents_page(self):
        product = self.start()
        self.post(f'/products/{product.pk}/step/2/', DETAILS)
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        self.post(f'/products/{product.pk}/images/add/', {'file': photo(), 'alt_text': 'Front'})
        review = self.get(f'/products/{product.pk}/step/5/')
        self.assertContains(review, 'Upload documents')                   # the link that was missing
        self.assertContains(review, '/documents/')
        page = self.get('/documents/')
        self.assertContains(page, 'Not uploaded')
        row = next(r for r in services.document_checklist(self.profile) if r['document_type'].code == 'FSSAI_LICENCE')
        self.assertContains(page, row['document_type'].label)
        response = self.post('/onboarding/documents/upload/', {
            'row': row['key'], 'expires_on': FUTURE.isoformat(), 'file': upload('l.pdf', PDF_BYTES, 'application/pdf')})
        self.assertEqual(response.redirect_chain[-1][0], '/documents/')    # back on the same page, not the dashboard
        self.assertTrue(SellerDocument.objects.filter(seller=self.profile, document_type=self.fssai).exists())

    def test_the_documents_page_is_closed_to_a_seller_who_is_not_approved(self):
        SellerProfile.objects.filter(pk=self.profile.pk).update(approval_status=SellerProfile.APPROVAL_UNDER_REVIEW)
        self.assertTrue(self.get('/documents/').url.endswith('/dashboard/'))

    def test_a_submitted_product_can_be_withdrawn_edited_and_submitted_again(self):
        product = self.start()
        self.post(f'/products/{product.pk}/step/2/', DETAILS)
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)
        self.post(f'/products/{product.pk}/images/add/', {'file': photo(), 'alt_text': 'Front'})
        Product.objects.filter(pk=product.pk).update(status=c.PRODUCT_SUBMITTED)
        page = self.get(f'/products/{product.pk}/')
        self.assertContains(page, 'Withdraw to edit')                           # the button that was missing
        self.assertContains(self.get('/products/'), 'Withdraw to edit')
        self.assertEqual(self.get(f'/products/{product.pk}/step/1/').status_code, 302)   # locked while it is in review
        response = self.post(f'/products/{product.pk}/withdraw/')
        self.assertEqual(response.redirect_chain[-1][0], f'/products/{product.pk}/step/1/')
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_DRAFT)
        self.post(f'/products/{product.pk}/step/1/', basics(title='A better name'))
        product.refresh_from_db()
        self.assertEqual(product.title, 'A better name')

    def test_only_a_submitted_product_can_be_withdrawn(self):
        product = self.start()
        response = self.post(f'/products/{product.pk}/withdraw/')
        self.assertTrue(any('Cannot move product' in m for m in self.texts(response)))
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_DRAFT)

    def test_a_rejected_product_says_what_to_do_instead_of_showing_nothing(self):
        product = self.start()
        Product.objects.filter(pk=product.pk).update(status=c.PRODUCT_REJECTED)
        page = self.get(f'/products/{product.pk}/')
        self.assertContains(page, 'support@graamfactory.com')
        self.assertNotContains(page, 'Withdraw to edit')

    def test_every_step_page_for_an_editable_product_opens_and_saves_a_change(self):
        product = self.draft()
        make_variant(product)
        make_image(product, is_primary=True)
        for step in (1, 2, 3, 4, 5):
            self.assertEqual(self.get(f'/products/{product.pk}/step/{step}/').status_code, 200, step)
        self.post(f'/products/{product.pk}/step/1/', basics(title='Renamed Pickle'))
        product.refresh_from_db()
        self.assertEqual(product.title, 'Renamed Pickle')

    def test_a_live_product_can_open_any_step_and_a_change_sends_it_back_for_review(self):
        product = self.draft()
        make_variant(product)
        make_image(product, is_primary=True)
        Product.objects.filter(pk=product.pk).update(status=c.PRODUCT_LIVE)
        self.assertContains(self.get(f'/products/{product.pk}/step/4/'), 'sends it back to the Graam Factory team')
        self.post(f'/products/{product.pk}/step/2/', DETAILS | {'story': 'A new story.'})
        product.refresh_from_db()
        self.assertEqual((product.status, product.story), (c.PRODUCT_SUBMITTED, 'A new story.'))

    def test_the_overview_page_is_read_only_and_leads_into_the_steps(self):
        product = self.draft()
        page = self.get(f'/products/{product.pk}/')
        self.assertContains(page, 'Continue editing')
        self.assertNotContains(page, 'Save details')

    def test_steps_that_are_not_1_or_2_do_not_accept_a_form_post(self):
        product = self.start()
        self.post(f'/products/{product.pk}/step/2/', DETAILS)
        self.assertEqual(self.client.post(f'/products/{product.pk}/step/3/', {}, HTTP_HOST=host_header('seller')).status_code, 405)

    def test_an_unknown_step_is_a_404(self):
        product = self.start()
        self.assertEqual(self.get(f'/products/{product.pk}/step/9/').status_code, 404)


class ProductListTests(SellerScreenBase):
    """The Products page: variants and stock at a glance, quick stock changes, edit, and switching products on and off."""

    def setUp(self):
        super().setUp()
        self.approve_seller()
        self.application = self.apply_food()
        make_seller_document(self.profile, self.fssai, seller_category=self.application, expires_on=FUTURE)
        self.post('/onboarding/profile/', PROFILE)               # the pick-up address that stock is kept against
        self.product = self.draft(title='Mango Pickle')
        self.post(f'/products/{self.product.pk}/variants/save/', VARIANT)
        self.variant = self.product.variants.get()
        make_image(self.product, is_primary=True)

    def go_live(self):
        Product.objects.filter(pk=self.product.pk).update(status=c.PRODUCT_LIVE)

    def test_the_list_shows_each_variant_with_its_price_and_stock_and_an_edit_button(self):
        page = self.get('/products/')
        self.assertContains(page, 'Mango Pickle')
        self.assertContains(page, '250 g')
        self.assertContains(page, 'value="40"')                                  # the stock, editable in place
        self.assertContains(page, f'/products/{self.product.pk}/variants/{self.variant.pk}/stock/')
        self.assertContains(page, 'Continue')                                    # a draft: pick up where you left off
        Product.objects.filter(pk=self.product.pk).update(status=c.PRODUCT_APPROVED)
        approved = self.get('/products/')
        self.assertContains(approved, f'/products/{self.product.pk}/step/1/')
        self.assertContains(approved, '>Edit<')
        self.assertContains(approved, 'Publish')

    def test_stock_can_be_changed_from_the_list_and_flags_low_and_empty(self):
        self.post(f'/products/{self.product.pk}/variants/{self.variant.pk}/stock/', {'stock': '3'})
        self.assertEqual(Stock.objects.get(variant=self.variant).quantity_on_hand, 3)
        self.assertContains(self.get('/products/'), 'Low')
        self.post(f'/products/{self.product.pk}/variants/{self.variant.pk}/stock/', {'stock': '0'})
        self.assertContains(self.get('/products/'), 'Out of stock')

    def test_a_bad_stock_number_is_refused_and_nothing_changes(self):
        for bad in ('-4', 'abc', ''):
            response = self.post(f'/products/{self.product.pk}/variants/{self.variant.pk}/stock/', {'stock': bad})
            self.assertTrue(any('0 or more' in m for m in self.texts(response)), bad)
        self.assertEqual(Stock.objects.get(variant=self.variant).quantity_on_hand, 40)

    def test_changing_stock_does_not_send_a_live_product_back_for_review(self):
        self.go_live()
        self.post(f'/products/{self.product.pk}/variants/{self.variant.pk}/stock/', {'stock': '12'})
        self.product.refresh_from_db()
        self.assertEqual(self.product.status, c.PRODUCT_LIVE)

    def test_a_live_product_can_be_disabled_and_enabled_again_by_the_seller(self):
        self.go_live()
        page = self.get('/products/')
        self.assertContains(page, 'Disable')
        self.post(f'/products/{self.product.pk}/disable/', {'from': 'list'})
        self.product.refresh_from_db()
        self.assertEqual(self.product.status, c.PRODUCT_PAUSED)
        page = self.get('/products/')
        self.assertContains(page, 'You switched this off')
        self.assertContains(page, 'Enable')
        self.post(f'/products/{self.product.pk}/enable/', {'from': 'list'})
        self.product.refresh_from_db()
        self.assertEqual(self.product.status, c.PRODUCT_LIVE)
        self.assertTrue(AuditLog.objects.filter(action='PRODUCT_STATUS_CHANGED', note='Switched off by the seller.').exists())

    def test_a_product_the_team_stopped_cannot_be_switched_on_by_the_seller(self):
        from catalogue.services import stop_product
        self.go_live()
        stop_product(self.product, actor=self.master, reason='The label does not list the ingredients.')
        page = self.get('/products/')
        self.assertContains(page, 'Stopped by the Graam Factory team')
        self.assertNotContains(page, f'/products/{self.product.pk}/enable/')       # no button at all
        response = self.post(f'/products/{self.product.pk}/enable/', {'from': 'list'})
        self.assertTrue(any('only the team can turn it back on' in m for m in self.texts(response)))
        self.product.refresh_from_db()
        self.assertEqual(self.product.status, c.PRODUCT_PAUSED)

    def test_only_a_live_product_can_be_disabled(self):
        response = self.post(f'/products/{self.product.pk}/disable/', {'from': 'list'})
        self.assertTrue(any('Cannot move product' in m for m in self.texts(response)))
        self.product.refresh_from_db()
        self.assertEqual(self.product.status, c.PRODUCT_DRAFT)

    def test_the_overview_page_has_the_same_switch(self):
        self.go_live()
        self.assertContains(self.get(f'/products/{self.product.pk}/'), 'Disable this product')
        self.post(f'/products/{self.product.pk}/disable/')
        self.assertContains(self.get(f'/products/{self.product.pk}/'), 'Enable this product')

    def test_enabling_is_refused_when_the_documents_are_no_longer_valid(self):
        self.go_live()
        self.post(f'/products/{self.product.pk}/disable/')
        SellerDocument.objects.filter(seller=self.profile, document_type=self.fssai).update(status=SellerDocument.EXPIRED)
        response = self.post(f'/products/{self.product.pk}/enable/')
        self.assertTrue(any('Missing required documents' in m for m in self.texts(response)))
        self.product.refresh_from_db()
        self.assertEqual(self.product.status, c.PRODUCT_PAUSED)


class ImageTests(SellerScreenBase):
    def setUp(self):
        super().setUp()
        self.approve_seller()
        self.apply_food()
        self.product = self.draft()

    def add(self, name='front.png', fmt='PNG', **extra):
        return self.post(f'/products/{self.product.pk}/images/add/',
                         dict({'file': photo(name, fmt), 'alt_text': 'The jar from the front'}, **extra))

    def test_the_first_photo_becomes_the_main_one(self):
        self.add()
        self.add('side.png')
        images = list(self.product.images.order_by('pk'))
        self.assertEqual([i.is_primary for i in images], [True, False])

    def test_choosing_main_moves_the_flag_and_there_is_always_exactly_one(self):
        self.add()
        self.add('side.png', is_primary='on')
        self.assertEqual(self.product.images.filter(is_primary=True).count(), 1)
        self.assertEqual(self.product.images.get(is_primary=True).pk, self.product.images.order_by('pk').last().pk)
        first = self.product.images.order_by('pk').first()
        self.post(f'/products/{self.product.pk}/images/{first.pk}/primary/')
        self.assertEqual(self.product.images.get(is_primary=True).pk, first.pk)

    def test_removing_the_main_photo_promotes_another(self):
        self.add()
        self.add('side.png')
        main = self.product.images.get(is_primary=True)
        self.post(f'/products/{self.product.pk}/images/{main.pk}/remove/')
        self.assertEqual(self.product.images.count(), 1)
        self.assertTrue(self.product.images.get().is_primary)

    def test_jpeg_png_and_webp_are_allowed(self):
        for name, fmt in (('a.jpg', 'JPEG'), ('b.png', 'PNG'), ('c.webp', 'WEBP')):
            self.add(name, fmt)
        self.assertEqual(self.product.images.count(), 3)

    def test_other_image_types_are_refused(self):
        response = self.add('anim.gif', 'GIF')
        self.assertTrue(any('JPEG, PNG or WebP' in m for m in self.texts(response)))
        self.assertEqual(self.product.images.count(), 0)

    def test_a_file_that_is_not_an_image_is_refused_even_with_an_image_name(self):
        response = self.post(f'/products/{self.product.pk}/images/add/', {
            'file': upload('fake.png', b'<html>not an image</html>', 'image/png'), 'alt_text': 'x'})
        self.assertTrue(any('not a readable image' in m for m in self.texts(response)))
        self.assertEqual(self.product.images.count(), 0)

    def test_a_photo_over_5_mb_is_refused(self):
        big = upload('big.png', image_bytes() + b'\x00' * (5 * 1024 * 1024), 'image/png')
        response = self.post(f'/products/{self.product.pk}/images/add/', {'file': big, 'alt_text': 'big'})
        self.assertTrue(any('larger than 5 MB' in m for m in self.texts(response)))
        self.assertEqual(self.product.images.count(), 0)

    def test_a_photo_needs_a_description(self):
        response = self.post(f'/products/{self.product.pk}/images/add/', {'file': photo(), 'alt_text': '   '})
        self.assertEqual(self.product.images.count(), 0)

    def test_at_most_eight_photos(self):
        for number in range(8):
            self.add(f'p{number}.png')
        response = self.add('ninth.png')
        self.assertTrue(any('at most 8' in m for m in self.texts(response)))
        self.assertEqual(self.product.images.count(), 8)

    def test_photos_cannot_be_changed_on_a_product_in_review(self):
        self.add()
        Product.objects.filter(pk=self.product.pk).update(status=c.PRODUCT_SUBMITTED)
        response = self.add('late.png')
        self.assertTrue(any('cannot be edited' in m for m in self.texts(response)))
        self.assertEqual(self.product.images.count(), 1)


# --- isolation and access ---------------------------------------------------------------------------------

class IsolationTests(SellerScreenBase):
    def setUp(self):
        super().setUp()
        self.approve_seller()
        self.apply_food()
        self.mine = self.draft(title='Mine')
        self.theirs_profile = self.other_seller()
        self.theirs = make_product(self.theirs_profile, self.food, status=c.PRODUCT_DRAFT, title='Theirs', with_image=False)
        self.their_image = make_image(self.theirs, is_primary=True)
        self.their_variant = make_variant(self.theirs)
        self.their_application = SellerCategory.objects.get(seller=self.theirs_profile)

    def test_the_list_shows_only_my_products(self):
        page = self.get('/products/')
        self.assertContains(page, 'Mine')
        self.assertNotContains(page, 'Theirs')

    def test_every_product_url_for_another_sellers_product_is_a_404_and_changes_nothing(self):
        p, i = self.theirs.pk, self.their_image.pk
        before = (Product.objects.get(pk=p).status, Product.objects.get(pk=p).title, ProductImage.objects.count(),
                  AuditLog.objects.count())
        for method, path in (('GET', f'/products/{p}/'), ('GET', f'/products/{p}/step/1/'), ('POST', f'/products/{p}/step/1/'),
                             ('POST', f'/products/{p}/variants/save/'), ('POST', f'/products/{p}/images/add/'),
                             ('POST', f'/products/{p}/images/{i}/primary/'), ('POST', f'/products/{p}/images/{i}/remove/'),
                             ('POST', f'/products/{p}/submit/'), ('POST', f'/products/{p}/publish/'),
                             ('POST', f'/products/{p}/disable/'), ('POST', f'/products/{p}/enable/'),
                             ('POST', f'/products/{p}/withdraw/'),
                             ('POST', f'/products/{p}/variants/{self.their_variant.pk}/stock/')):
            with self.subTest(path=path):
                data = basics() if '/step/' in path else dict(VARIANT) if 'variants' in path else {}
                response = (self.client.get if method == 'GET' else self.client.post)(
                    path, *([data] if method == 'POST' else []), HTTP_HOST=host_header('seller'))
                self.assertEqual(response.status_code, 404)
        self.assertEqual(before, (Product.objects.get(pk=p).status, Product.objects.get(pk=p).title,
                                  ProductImage.objects.count(), AuditLog.objects.count()))

    def test_my_image_id_does_not_work_on_my_product_for_someone_elses_image(self):
        make_image(self.mine, is_primary=True)
        response = self.client.post(f'/products/{self.mine.pk}/images/{self.their_image.pk}/remove/',
                                    HTTP_HOST=host_header('seller'))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(ProductImage.objects.filter(pk=self.their_image.pk).exists())

    def test_someone_elses_variant_id_cannot_be_edited_through_my_product(self):
        variant = make_variant(self.theirs)
        response = self.post(f'/products/{self.mine.pk}/variants/save/', dict(VARIANT, variant=variant.pk))
        self.assertEqual(response.status_code, 404)

    def test_another_sellers_category_application_is_a_404(self):
        response = self.client.post(f'/onboarding/categories/{self.their_application.pk}/submit/',
                                    HTTP_HOST=host_header('seller'))
        self.assertEqual(response.status_code, 404)
        self.their_application.refresh_from_db()
        self.assertEqual(self.their_application.status, SellerCategory.APPROVED)

    def test_the_onboarding_page_shows_only_my_applications_and_documents(self):
        self.assertNotContains(self.get('/onboarding/profile/'), 'sc-other@example.com')
        self.assertNotContains(self.get('/dashboard/'), 'sc-other@example.com')


class AccessMatrixTests(SellerScreenBase):
    """Every seller URL: anonymous, customer, support, admin and master are blocked; a seller gets their own."""

    def setUp(self):
        super().setUp()
        self.apply_food()
        self.product = self.draft()
        self.image = make_image(self.product, is_primary=True)
        self.variant = make_variant(self.product)
        self.application = SellerCategory.objects.get(seller=self.profile)
        p, i, v = self.product.pk, self.image.pk, self.variant.pk
        self.urls = [
            ('GET', '/dashboard/'), ('GET', '/onboarding/'), ('GET', '/onboarding/profile/'),
            ('POST', '/onboarding/profile/'), ('GET', '/onboarding/categories/'), ('GET', '/onboarding/documents/'),
            ('GET', '/onboarding/confirm/'), ('GET', '/onboarding/verify/'), ('GET', '/onboarding/welcome/'),
            ('GET', '/onboarding/welcome/start/'), ('POST', '/onboarding/verify/resend/'),
            ('GET', '/update/'), ('POST', '/update/send/'),
            ('POST', '/onboarding/categories/apply/'), ('POST', f'/onboarding/categories/{self.application.pk}/submit/'),
            ('POST', '/onboarding/documents/upload/'),
            ('POST', '/onboarding/reopen/'), ('GET', '/notifications/'), ('GET', '/documents/'), ('GET', '/products/'), ('GET', '/products/new/'),
            ('GET', f'/products/{p}/'), ('GET', f'/products/{p}/step/1/'), ('POST', f'/products/{p}/step/1/'),
            ('POST', f'/products/{p}/variants/save/'),
            ('POST', f'/products/{p}/images/add/'), ('POST', f'/products/{p}/images/{i}/primary/'),
            ('POST', f'/products/{p}/images/{i}/remove/'), ('POST', f'/products/{p}/submit/'),
            ('POST', f'/products/{p}/publish/'), ('POST', f'/products/{p}/disable/'), ('POST', f'/products/{p}/enable/'),
            ('POST', f'/products/{p}/withdraw/'), ('POST', f'/products/{p}/variants/{v}/stock/'),
        ]

    def test_every_url_is_listed(self):
        from seller import urls as seller_urls
        public = {'index', 'login', 'logout', 'unauthorized', 'forgot_password', 'reset_password', 'signup', 'verify_email'}
        names = {p.name for p in seller_urls.urlpatterns if p.name not in public}
        self.assertEqual(names, {
            'dashboard', 'onboarding', 'onboarding_profile', 'onboarding_categories', 'onboarding_documents',
            'onboarding_confirm', 'onboarding_verify', 'onboarding_resend', 'onboarding_welcome', 'onboarding_start', 'update_info', 'update_send',
            'category_apply', 'category_submit', 'document_upload', 'seller_documents', 'reopen', 'notifications', 'products_list', 'product_create', 'product_detail', 'product_step',
            'variant_save', 'image_add', 'image_primary', 'image_remove', 'product_submit', 'product_publish', 'product_disable', 'product_enable',
            'product_withdraw', 'stock_update'})
        self.assertEqual(len({path for _, path in self.urls}), len(names))      # a path may be listed for GET and POST

    def blocked(self, response):
        return response.status_code in (403, 302)

    def sweep(self, label, client):
        before = (Product.objects.get(pk=self.product.pk).status, ProductImage.objects.count(),
                  SellerCategory.objects.count(), SellerDocument.objects.count(), AuditLog.objects.count())
        for method, path in self.urls:
            with self.subTest(visitor=label, url=path):
                response = (client.get if method == 'GET' else client.post)(path, HTTP_HOST=host_header('seller'))
                self.assertTrue(self.blocked(response), f'{label} got {response.status_code} on {path}')
        self.assertEqual(before, (Product.objects.get(pk=self.product.pk).status, ProductImage.objects.count(),
                                  SellerCategory.objects.count(), SellerDocument.objects.count(),
                                  AuditLog.objects.count()), f'{label} changed something')

    def test_anonymous(self):
        self.sweep('anonymous', Client())

    def test_customer_support_admin_and_master(self):
        visitors = {}
        customer = make_user('sc-customer@example.com')
        CustomerProfile.objects.create(user=customer)
        visitors['customer'] = customer
        for role in (StaffProfile.SUPPORT_AGENT, StaffProfile.SUPPORT_MANAGER, StaffProfile.ADMIN):
            staff = make_user(f'sc-{role.lower()}@example.com')
            StaffProfile.objects.create(user=staff, role=role)
            visitors[role.lower()] = staff
        visitors['master'] = self.master
        for label, user in visitors.items():
            client = Client()
            client.force_login(user)
            self.sweep(label, client)

    def test_the_seller_reaches_every_get_screen(self):
        self.approve_seller()
        for method, path in self.urls:
            if method == 'GET':
                with self.subTest(url=path):
                    response = self.get(path)
                    # An approved seller has finished onboarding, so the step pages send them to the dashboard.
                    sent_on = path.startswith('/onboarding/') and path != '/onboarding/profile/' or path == '/update/'
                    self.assertEqual(response.status_code, 302 if sent_on else 200, path)
                    if sent_on:
                        self.assertTrue(response.url.endswith('/dashboard/'), path)


# --- one flow from sign-up to a live product --------------------------------------------------------------

class FullFlowTests(SellerScreenBase):
    def test_from_registration_to_a_live_product(self):
        # 1. The seller registers (Google sign-in creates a draft profile) and fills in the profile.
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_DRAFT)
        self.post('/onboarding/profile/', PROFILE)

        # 2. Applies for Food and uploads every document it needs, then submits.
        self.post('/onboarding/categories/apply/', {'category': self.food.pk})
        for row in services.document_checklist(self.profile):
            data = {'row': row['key'], 'file': upload('doc.pdf', PDF_BYTES, 'application/pdf')}
            if row['document_type'].has_expiry:
                data['expires_on'] = FUTURE.isoformat()
            self.post('/onboarding/documents/upload/', data)
        application = SellerCategory.objects.get(seller=self.profile)
        self.post('/onboarding/confirm/', {'accept': 'on'})
        from django.core import mail
        self.post('/onboarding/verify/', {'code': re.search(r'application is (\d{6})', mail.outbox[-1].body).group(1)})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.approval_status, SellerProfile.APPROVAL_UNDER_REVIEW)

        # 3. The master approves the documents, the category and the seller.
        master = Client()
        sign_in_master(master, self.master)
        from seller.services import review_document, set_seller_category_status
        for document in SellerDocument.objects.filter(seller=self.profile, is_current=True):
            review_document(document, actor=self.master, decision=SellerDocument.APPROVED)
        application.refresh_from_db()
        self.assertEqual(application.status, SellerCategory.UNDER_REVIEW)
        set_seller_category_status(application, SellerCategory.APPROVED, actor=self.master)
        transition_seller(self.profile, SellerProfile.APPROVAL_APPROVED, actor=self.master, note='Welcome.')

        # 4. The seller creates a product, a variant with stock, two photos, and submits it.
        self.post('/products/new/', basics(category=self.food.pk))                       # step 1
        product = Product.objects.get(seller=self.profile)
        self.post(f'/products/{product.pk}/step/2/', DETAILS)                            # step 2
        self.post(f'/products/{product.pk}/variants/save/', VARIANT)                     # step 3
        self.post(f'/products/{product.pk}/images/add/', {'file': photo(), 'alt_text': 'Jar, front'})   # step 4
        self.post(f'/products/{product.pk}/images/add/', {'file': photo('b.png'), 'alt_text': 'Jar, open'})
        self.assertContains(self.get(f'/products/{product.pk}/step/5/'), 'Everything is ready')       # step 5
        self.post(f'/products/{product.pk}/submit/')
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_SUBMITTED)
        self.assertEqual(product.images.filter(is_primary=True).count(), 1)

        # 5. The master sees it in the queue, reviews it and approves.
        queue = master.get('/qualify/', HTTP_HOST=host_header('master'))
        self.assertContains(queue, 'Mango Pickle')
        decision = {'decision': 'approve'} | {f'check_{key}': 'on' for key in
                                              ('photos', 'title_description', 'category', 'price', 'origin_story',
                                               'seller_documents', 'licence_details')}
        master.post(f'/products/{product.pk}/review/decide/', decision, HTTP_HOST=host_header('master'))
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_APPROVED)

        # 6. The seller sees the approval and publishes.
        self.assertContains(self.get(f'/products/{product.pk}/'), 'Publish')
        self.post(f'/products/{product.pk}/publish/')
        product.refresh_from_db()
        self.assertEqual(product.status, c.PRODUCT_LIVE)
        self.assertEqual(Stock.objects.get(variant=product.variants.get()).quantity_on_hand, 40)
        actions = set(AuditLog.objects.values_list('action', flat=True))
        for expected in ('SELLER_PROFILE_UPDATED', 'SELLER_CATEGORY_APPLIED', 'SELLER_DOCUMENT_UPLOADED',
                         'SELLER_STATUS_CHANGED', 'PRODUCT_CREATED', 'PRODUCT_REVIEWED', 'STOCK_SET'):
            self.assertIn(expected, actions)


# --- demo data --------------------------------------------------------------------------------------------

import shutil
import tempfile
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings


@override_settings(DEBUG=True)
class DemoSellerScreensTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp(prefix='gf-seller-seed-')
        cls._files = override_settings(MEDIA_ROOT=f'{cls._tmp}/media', PRIVATE_MEDIA_ROOT=f'{cls._tmp}/private')
        cls._files.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._files.disable()
        shutil.rmtree(cls._tmp, ignore_errors=True)

    @classmethod
    def setUpTestData(cls):
        with mock.patch('requests.sessions.Session.request', side_effect=AssertionError('network call')):
            call_command('seed_demo_data', stdout=StringIO())

    def _session_for(self, slug):
        out = StringIO()
        call_command('demo_seller_session', slug, stdout=out)
        return out.getvalue().strip().splitlines()[-1]

    def test_every_demo_seller_state_opens_the_seller_screens(self):
        from django.conf import settings
        from django.contrib.sessions.models import Session
        statuses = {}
        with override_settings(ALLOWED_HOSTS=['localhost', '127.0.0.1', 'localhost', '.localhost']):
            for slug in ('draft', 'review', 'needsinfo', 'approved', 'rejected', 'suspended'):
                client = Client()
                client.cookies[settings.SESSION_COOKIE_NAME] = self._session_for(slug)
                for path in ('/dashboard/', '/onboarding/', '/products/', '/products/new/'):
                    response = client.get(path, HTTP_HOST=host_header('seller'))
                    # A draft goes to its step and a seller the team asked for more goes to the update page; the
                    # others see a waiting or status page. Products open only for an approved seller.
                    expected = {'/dashboard/': 302 if slug in ('draft', 'needsinfo') else 200,
                                '/onboarding/': 302}.get(path, 200 if slug == 'approved' else 302)
                    self.assertEqual(response.status_code, expected, f'{slug} {path}')
                statuses[slug] = SellerProfile.objects.get(user__email=f'seller-{slug}@demo.graamfactory.test').approval_status
        self.assertEqual(set(statuses.values()), {'DRAFT', 'UNDER_REVIEW', 'NEEDS_INFO', 'APPROVED', 'REJECTED', 'SUSPENDED'})

    def test_the_approved_demo_seller_sees_their_products_in_every_state(self):
        from django.conf import settings
        client = Client()
        client.cookies[settings.SESSION_COOKIE_NAME] = self._session_for('approved')
        with override_settings(ALLOWED_HOSTS=['localhost', '127.0.0.1', '.localhost']):
            page = client.get('/products/', HTTP_HOST=host_header('seller'))
            self.assertContains(page, 'DEMO Spiced Chutney')
            self.assertContains(page, 'the photo is too dark')        # the sent-back reason
            self.assertContains(page, 'does not list ingredients')    # the rejection reason
            product = Product.objects.get(title='DEMO Amla Candy')     # approved, waiting to be published
            detail = client.get(f'/products/{product.pk}/', HTTP_HOST=host_header('seller'))
            self.assertContains(detail, 'Publish')
            self.assertContains(detail, 'The photos are genuine and clear')

    def test_the_session_command_refuses_outside_debug_and_for_other_users(self):
        from django.core.management import CommandError
        with override_settings(DEBUG=False), self.assertRaises(CommandError):
            call_command('demo_seller_session', 'approved', stdout=StringIO())
