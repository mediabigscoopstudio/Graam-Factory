from django.contrib.admin.sites import site as admin_site
from django.core.exceptions import ValidationError
from django.test import TestCase

from accounts.admin import SellerProfileAdmin
from accounts.models import ConsentRecord, SellerProfile
from accounts.services import current_consent, record_consent
from accounts.validators import validate_e164_phone, validate_gstin, validate_pan

from .base import HostTestCase, host_header
from .helpers import make_seller, make_staff, make_user, sign_in_master
from accounts.permissions import SUPER_ADMIN


class IdentifierValidatorTests(TestCase):
    def test_pan_accepts_valid_and_rejects_invalid(self):
        validate_pan('ABCDE1234F')
        for bad in ['ABCDE12345', 'abcde1234f', 'ABCD1234EF', 'ABCDE1234', '']:
            with self.subTest(value=bad), self.assertRaises(ValidationError):
                validate_pan(bad)

    def test_gstin_accepts_valid_and_rejects_invalid(self):
        validate_gstin('27ABCDE1234F1Z5')
        for bad in ['27ABCDE1234F1X5', '27ABCDE1234F0Z5', '2AABCDE1234F1Z5', '27ABCDE1234F1Z']:
            with self.subTest(value=bad), self.assertRaises(ValidationError):
                validate_gstin(bad)

    def test_phone_must_be_e164(self):
        validate_e164_phone('+919876543210')
        for bad in ['9876543210', '+0919876543210', '+91 98765 43210', '+91']:
            with self.subTest(value=bad), self.assertRaises(ValidationError):
                validate_e164_phone(bad)


class MaskedPanTests(HostTestCase):
    def setUp(self):
        self.profile = make_seller('pan-holder@example.com', pan='ABCDE1234F')
        self.admin_user = make_staff('pan-admin@example.com', SUPER_ADMIN)
        self.admin_user.is_staff = True
        self.admin_user.is_superuser = True
        self.admin_user.save()

    def test_pan_masked_shows_last_four_only(self):
        self.assertEqual(self.profile.pan_masked, '******234F')

    def test_pan_masked_empty_when_no_pan(self):
        other = make_seller('no-pan@example.com')
        self.assertEqual(other.pan_masked, '')

    def test_raw_pan_is_excluded_from_admin_form(self):
        model_admin = SellerProfileAdmin(SellerProfile, admin_site)
        self.assertIn('pan', model_admin.exclude)
        self.assertIn('pan_masked', model_admin.readonly_fields)

    def test_admin_list_page_never_contains_raw_pan(self):
        sign_in_master(self.client, self.admin_user)
        response = self.client.get('/admin/accounts/sellerprofile/', HTTP_HOST=host_header('master'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'ABCDE1234F')
        self.assertContains(response, '******234F')

    def test_admin_detail_page_never_contains_raw_pan(self):
        sign_in_master(self.client, self.admin_user)
        response = self.client.get(
            f'/admin/accounts/sellerprofile/{self.profile.pk}/change/',
            HTTP_HOST=host_header('master'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'ABCDE1234F')


class ConsentTests(TestCase):
    def setUp(self):
        self.user = make_user('consent@example.com')

    def test_no_record_means_not_granted(self):
        self.assertFalse(current_consent(self.user, ConsentRecord.PURPOSE_MARKETING))

    def test_latest_decision_wins(self):
        record_consent(self.user, ConsentRecord.PURPOSE_MARKETING, granted=True,
                       policy_version='v1', source=ConsentRecord.SOURCE_SIGNUP)
        self.assertTrue(current_consent(self.user, ConsentRecord.PURPOSE_MARKETING))

        record_consent(self.user, ConsentRecord.PURPOSE_MARKETING, granted=False,
                       policy_version='v1', source=ConsentRecord.SOURCE_SETTINGS)
        self.assertFalse(current_consent(self.user, ConsentRecord.PURPOSE_MARKETING))

        record_consent(self.user, ConsentRecord.PURPOSE_MARKETING, granted=True,
                       policy_version='v2', source=ConsentRecord.SOURCE_FOOTER)
        self.assertTrue(current_consent(self.user, ConsentRecord.PURPOSE_MARKETING))

    def test_history_is_kept_not_overwritten(self):
        for granted in (True, False, True):
            record_consent(self.user, ConsentRecord.PURPOSE_ANALYTICS, granted=granted,
                           policy_version='v1', source=ConsentRecord.SOURCE_SETTINGS)
        self.assertEqual(ConsentRecord.objects.filter(user=self.user).count(), 3)

    def test_purposes_are_independent(self):
        record_consent(self.user, ConsentRecord.PURPOSE_MARKETING, granted=True,
                       policy_version='v1', source=ConsentRecord.SOURCE_SIGNUP)
        self.assertFalse(current_consent(self.user, ConsentRecord.PURPOSE_ANALYTICS))
