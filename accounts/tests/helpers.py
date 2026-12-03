"""Shared factory helpers for accounts tests. Keep setup here, not copy-pasted."""
from django.conf import settings

from accounts.models import SellerProfile, StaffProfile, User
from accounts.permissions import MASTER_SESSION_KEY

PASSWORD = 'pw12345!'


def make_user(email, **extra):
    return User.objects.create_user(email=email, password=PASSWORD, **extra)


def make_seller(email='seller@example.com', *, status=SellerProfile.APPROVAL_DRAFT, **profile_fields):
    user = make_user(email)
    profile = SellerProfile.objects.create(user=user, **profile_fields)
    if status != SellerProfile.APPROVAL_DRAFT:
        SellerProfile.objects.filter(pk=profile.pk).update(approval_status=status)
        profile.refresh_from_db()
    return profile


def make_staff(email, role):
    user = make_user(email)
    StaffProfile.objects.create(user=user, role=role)
    return user


def sign_in_master(client, user):
    """Signs in exactly as the master password login does: the session carries the master key."""
    client.force_login(user)
    session = client.session
    session[MASTER_SESSION_KEY] = user.pk
    session.save()
    # The master host reads its own cookie, not the shared one.
    from accounts.middleware import MASTER_SESSION_COOKIE
    client.cookies[MASTER_SESSION_COOKIE] = client.cookies[settings.SESSION_COOKIE_NAME].value
    del client.cookies[settings.SESSION_COOKIE_NAME]       # as in the browser: the master login is not in the shared cookie
