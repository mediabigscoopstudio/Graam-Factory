"""Print a browser session cookie for one DEMO seller, so the seller screens can be viewed without Google sign-in.

DEBUG only, and only for the demo sellers made by seed_demo_data (email ending @demo.graamfactory.test).
The seller host signs in with Google only, and demo users have no password, so this is the one way in.
"""
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.sessions.backends.db import SessionStore
from django.core.management.base import BaseCommand, CommandError

from accounts.models import User

DOMAIN = 'demo.graamfactory.test'
SLUGS = ('draft', 'review', 'needsinfo', 'approved', 'rejected', 'suspended')


class Command(BaseCommand):
    help = 'Print a session cookie that signs you in as a DEMO seller (DEBUG only).'

    def add_arguments(self, parser):
        parser.add_argument('slug', choices=SLUGS, help='Which demo seller: ' + ', '.join(SLUGS))

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError('demo_seller_session only runs when DEBUG is true.')
        user = User.objects.filter(email=f'seller-{options["slug"]}@{DOMAIN}').first()
        if user is None:
            raise CommandError('No demo seller found. Run seed_demo_data first.')
        session = SessionStore()
        session[SESSION_KEY] = str(user.pk)
        session[BACKEND_SESSION_KEY] = 'django.contrib.auth.backends.ModelBackend'
        session[HASH_SESSION_KEY] = user.get_session_auth_hash()
        session.create()
        self.stdout.write(f'Signed in as {user.email}.')
        self.stdout.write(f'In your browser, open http://seller.{settings.PARENT_HOST}/login/ , open the developer tools,')
        self.stdout.write(f'add a cookie on that site named {settings.SESSION_COOKIE_NAME} with this value, then go to /onboarding/:')
        self.stdout.write(session.session_key)
