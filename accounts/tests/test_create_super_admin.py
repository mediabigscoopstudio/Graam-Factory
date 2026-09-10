from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from accounts.models import StaffProfile, User


class CreateSuperAdminCommandTests(TestCase):
    @patch('getpass.getpass', return_value='S3cure-Pass!')
    def test_creates_user_and_staff_profile(self, mock_getpass):
        out = StringIO()
        call_command('create_super_admin', email='root@example.com', stdout=out)

        user = User.objects.get(email='root@example.com')
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.check_password('S3cure-Pass!'))
        self.assertEqual(user.staff_profile.role, StaffProfile.SUPER_ADMIN)

    @patch('getpass.getpass', return_value='S3cure-Pass!')
    def test_rejects_duplicate_email(self, mock_getpass):
        User.objects.create_user(email='root@example.com')
        with self.assertRaises(Exception):
            call_command('create_super_admin', email='root@example.com', stdout=StringIO())
