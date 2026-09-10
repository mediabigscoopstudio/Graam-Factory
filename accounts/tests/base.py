from django.conf import settings
from django.test import TestCase, override_settings

# django-hosts bakes PARENT_HOST into each host's matching regex at import
# time, so tests can't override it dynamically — instead we read whatever
# PARENT_HOST is actually configured and build matching Host headers/
# ALLOWED_HOSTS from it, so the suite works regardless of the developer's
# local .env value.
PARENT_HOST = settings.PARENT_HOST
_HOST_ROOT = PARENT_HOST.split(':')[0]


def host_header(subdomain):
    """e.g. host_header('seller') -> 'seller.graamfactory.localhost:8000'."""
    return f'{subdomain}.{PARENT_HOST}'


@override_settings(ALLOWED_HOSTS=['localhost', '127.0.0.1', _HOST_ROOT, f'.{_HOST_ROOT}'])
class HostTestCase(TestCase):
    pass
