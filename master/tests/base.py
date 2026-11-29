from django.core.cache import cache
from django.test import TestCase, override_settings

from accounts.models import CustomerProfile, SellerProfile, StaffProfile, User
from accounts.tests.base import HostTestCase, host_header

PASSWORD = 'pw12345!'


class MasterHostTestCase(HostTestCase):
    """Base for master-host tests. Clears the login throttle between tests."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def master_get(self, path, data=None, **extra):
        return self.client.get(path, data or {}, HTTP_HOST=host_header('master'), **extra)

    def master_post(self, path, data=None, **extra):
        return self.client.post(path, data or {}, HTTP_HOST=host_header('master'), **extra)

    def make_master(self, email='master@example.com'):
        user = User.objects.create_superuser(email=email, password=PASSWORD)
        StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
        return user

    def make_user(self, email, **extra):
        return User.objects.create_user(email=email, password=PASSWORD, **extra)
