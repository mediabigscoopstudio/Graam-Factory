"""The email code a seller enters before the application goes to the team.

A six-digit code is emailed to the address the seller signed up with. Only a keyed hash of it is kept, in the seller's
own session, with an expiry and a count of wrong tries. Nothing about the code is written to the audit log.
"""
import hashlib
import hmac
import secrets
import time

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail

from audit.services import log_event

SESSION_KEY = 'onboarding_code'
DECLARED_KEY = 'onboarding_declared'
CODE_LIFETIME = 10 * 60
RESEND_AFTER = 60
MAX_TRIES = 5


def _hash(user, code):
    return hmac.new(settings.SECRET_KEY.encode(), f'{user.pk}:{code}'.encode(), hashlib.sha256).hexdigest()


def record_declaration(request):
    request.session[DECLARED_KEY] = True


def declaration_recorded(request):
    return bool(request.session.get(DECLARED_KEY))


def seconds_until_resend(request):
    state = request.session.get(SESSION_KEY)
    return max(0, int(RESEND_AFTER - (time.time() - state['sent']))) if state else 0


def send_code(request, user):
    """Email a fresh code. Refuses a second code inside the resend wait, so the button cannot be used to flood a mailbox."""
    if seconds_until_resend(request):
        raise ValidationError(f'Please wait {seconds_until_resend(request)} seconds before asking for another code.')
    code = f'{secrets.randbelow(10**6):06d}'
    request.session[SESSION_KEY] = {'h': _hash(user, code), 'exp': time.time() + CODE_LIFETIME,
                                    'sent': time.time(), 'tries': 0}
    send_mail('Your Graam Factory confirmation code',
              f'Hello {user.first_name or "there"},\n\nYour code to send your seller application is {code}.\n'
              f'It works for {CODE_LIFETIME // 60} minutes. If you did not ask for it, ignore this message.\n',
              None, [user.email])
    log_event(actor=user, action='SELLER_SUBMIT_CODE_SENT', app_label='accounts', model='user',
              object_id=user.pk, request=request)


def check_code(request, user, code):
    """Raise ValidationError unless `code` is the live code for this person. A right code is used up."""
    state = request.session.get(SESSION_KEY)
    if not state or time.time() > state['exp']:
        request.session.pop(SESSION_KEY, None)
        raise ValidationError('That code has expired. Ask for a new one.')
    if state['tries'] >= MAX_TRIES:
        request.session.pop(SESSION_KEY, None)
        raise ValidationError('Too many wrong tries. Ask for a new code.')
    if not hmac.compare_digest(state['h'], _hash(user, (code or '').strip())):
        state['tries'] += 1
        request.session[SESSION_KEY] = state
        raise ValidationError('That code is not right. Check the email and try again.')
    request.session.pop(SESSION_KEY, None)
    request.session.pop(DECLARED_KEY, None)
