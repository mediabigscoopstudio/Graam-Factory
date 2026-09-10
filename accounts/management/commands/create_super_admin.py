import getpass

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import StaffProfile, User


class Command(BaseCommand):
    help = 'Bootstraps the first SUPER_ADMIN: creates a User (with staff/superuser flags) and its StaffProfile.'

    def add_arguments(self, parser):
        parser.add_argument('--email', help='Email address for the super admin.')

    def handle(self, *args, **options):
        email = options.get('email') or input('Email: ')
        if User.objects.filter(email__iexact=email).exists():
            raise CommandError(f'A user with email {email} already exists.')

        password = getpass.getpass('Password: ')
        password_confirm = getpass.getpass('Password (again): ')
        if password != password_confirm:
            raise CommandError('Passwords did not match.')

        with transaction.atomic():
            user = User.objects.create_superuser(email=email, password=password, email_verified=True)
            StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)

        self.stdout.write(self.style.SUCCESS(f'Created SUPER_ADMIN {email}.'))
