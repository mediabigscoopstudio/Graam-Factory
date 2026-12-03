"""Seller sign-up with email, email confirmation, and password reset.

The rules live here; the seller views only collect the form and show the reply.

- Sign-up takes a name, an email and a password. Nothing is created that can log in until the emailed link is used
  (it lasts 24 hours). Using it confirms the email and creates the seller profile as a draft.
- "Forgot password?" always gives the same reply, whether or not the email has an account. The emailed link works
  once and for one hour. Saving a new password signs every other session out, sends an email and puts a notice under
  the bell.
- No token, password or full link is ever written to the audit log.
"""
from django.conf import settings
from django.contrib.auth import password_validation
from django.contrib.auth.tokens import default_token_generator
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django_hosts.resolvers import reverse

from audit.services import log_event

from .emailing import send_branded_email

from .models import Notification, SellerProfile, User

VERIFY_SALT = 'graam.seller-email-verify'


class LinkInvalid(ValidationError):
    """The emailed link is wrong, used up, or too old."""


def absolute_url(name, *args, host='seller'):
    """A full link for an email, on the given host (for example the seller dashboard)."""
    return f'{settings.URL_SCHEME}:{reverse(name, args=args, host=host)}'


# --- sign-up and email confirmation ------------------------------------------------------------------------------

def verification_token(user):
    return signing.dumps({'u': user.pk, 'e': user.email.lower()}, salt=VERIFY_SALT)


def _clean_signup(name, email, password):
    name = (name or '').strip()
    email = (email or '').strip().lower()
    if not name:
        raise ValidationError('Enter your name.')
    if len(name) > 150:
        raise ValidationError('That name is too long.')
    try:
        validate_email(email)
    except ValidationError:
        raise ValidationError('Enter a valid email address.')
    password_validation.validate_password(password or '', user=User(email=email, first_name=name))
    return name, email


def sign_up_with_email(*, name, email, password, request=None):
    """Start a seller account. Always ends the same way for the visitor ("check your email").

    Raises ValidationError only for a form the person can fix (no name, bad email, weak password). What happens next
    depends on the email, but the caller cannot tell: a new address gets a confirmation link, an unconfirmed one gets
    a fresh link and the new password, and a confirmed account gets a note saying it already exists.
    """
    name, email = _clean_signup(name, email, password)
    user = User.objects.filter(email__iexact=email).first()
    if user is None:
        with transaction.atomic():
            user = User.objects.create_user(email=email, password=password, first_name=name, email_verified=False)
            log_event(actor=None, action='SELLER_SIGNUP_STARTED', app_label='accounts', model='user',
                      object_id=user.pk, request=request)
        _send_confirmation(user)
    elif not user.email_verified:
        # Not confirmed yet, so nobody has proved they own this address: the latest form wins.
        user.first_name = name
        user.set_password(password)
        user.save(update_fields=['first_name', 'password'])
        log_event(actor=None, action='SELLER_SIGNUP_RESENT', app_label='accounts', model='user',
                  object_id=user.pk, request=request)
        _send_confirmation(user)
    else:
        send_branded_email(
            user.email, 'You already have a Graam Factory account', name=user.first_name,
            heading='You already have an account',
            lines=['Someone used this email to start a seller account, but you already have one.',
                   f'Forgot your password? Reset it here: {absolute_url("forgot_password")}'],
            button=('Log in', absolute_url('login')),
            note='If this was not you, you can ignore this message.', preheader='You already have a seller account.')


def _send_confirmation(user):
    link = absolute_url('verify_email', verification_token(user))
    send_branded_email(
        user.email, 'Confirm your email for Graam Factory', name=user.first_name,
        heading='Confirm your email',
        lines=['Welcome to Graam Factory! Confirm your email to finish creating your seller account.',
               'This link works for 24 hours.'],
        button=('Confirm my email', link), note='If you did not ask for it, ignore this message.',
        preheader='One tap to finish creating your seller account.')


def confirm_email(token, *, request=None):
    """Use the emailed link: confirm the address and create the seller profile (a draft). Safe to use twice."""
    try:
        data = signing.loads(token, salt=VERIFY_SALT, max_age=settings.EMAIL_VERIFY_MAX_AGE)
        user = User.objects.get(pk=data['u'], email__iexact=data['e'])
    except (signing.BadSignature, User.DoesNotExist, KeyError):
        raise LinkInvalid('This link is not valid or has expired. Sign up again to get a new one.')
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        changed = not user.email_verified
        if changed:
            user.email_verified = True
            user.save(update_fields=['email_verified'])
        profile, created = SellerProfile.objects.get_or_create(user=user)
        if changed or created:
            log_event(actor=None, action='SELLER_EMAIL_CONFIRMED', app_label='accounts', model='user',
                      object_id=user.pk, after={'profile_created': created}, request=request)
    return user


# --- forgot password -----------------------------------------------------------------------------------------------

def request_password_reset(email, *, request=None):
    """Email a reset link to a seller who has an account. Returns nothing: the reply must never depend on the email."""
    email = (email or '').strip()
    user = User.objects.filter(email__iexact=email, is_active=True).first() if email else None
    if user is None or not user.is_seller:
        return
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    link = absolute_url('reset_password', uid, default_token_generator.make_token(user))
    log_event(actor=None, action='PASSWORD_RESET_REQUESTED', app_label='accounts', model='user',
              object_id=user.pk, request=request)
    send_branded_email(
        user.email, 'Reset your Graam Factory password', name=user.first_name,
        heading='Reset your password',
        lines=['Use the button below to choose a new password. The link works once and for one hour.'],
        button=('Choose a new password', link),
        note='If you did not ask for it, ignore this message: your password has not changed.',
        preheader='Choose a new password for your seller account.')


def user_for_reset(uidb64, token):
    """The user a reset link belongs to, or LinkInvalid if the link is wrong, used or expired."""
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(uidb64)), is_active=True)
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        raise LinkInvalid('This link is not valid or has expired. Ask for a new one.')
    if not user.is_seller or not default_token_generator.check_token(user, token):
        raise LinkInvalid('This link is not valid or has expired. Ask for a new one.')
    return user


def reset_password(uidb64, token, new_password, confirm_password, *, request=None):
    """Save the new password (typed twice). Every other session is signed out, and the person is told."""
    user = user_for_reset(uidb64, token)
    if new_password != confirm_password:
        raise ValidationError('The two passwords are not the same.')
    password_validation.validate_password(new_password, user=user)
    with transaction.atomic():
        user.set_password(new_password)
        user.save(update_fields=['password'])          # a new password hash ends every session and every old link
        Notification.objects.create(
            user=user, title='Your password was changed',
            body='If this was not you, reset your password again now and tell Graam Factory support.')
        log_event(actor=None, action='PASSWORD_RESET_DONE', app_label='accounts', model='user',
                  object_id=user.pk, request=request)
    send_branded_email(
        user.email, 'Your Graam Factory password was changed', name=user.first_name,
        heading='Your password was changed',
        lines=['If this was you, there is nothing more to do.',
               'If it was not you, reset your password again now.'],
        details=[('Changed on', f'{timezone.now():%d %b %Y, %H:%M} UTC')],
        button=('Reset my password', absolute_url('forgot_password')),
        preheader='Your seller password was just changed.')
    return user
