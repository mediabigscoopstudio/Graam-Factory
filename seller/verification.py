"""The email code a seller enters before the application goes to the team.

Rules (all checked on the server, never trusted from the browser):
- A six-digit code, made with `secrets`, is emailed to the address the seller signed up with.
- It works for 30 seconds. After that it is dead, and a fresh one is sent (by the page, or at the next try).
- Only the newest code is ever accepted: a new code replaces the old one, which can no longer pass.
- Only a keyed hash (HMAC with the site secret, the user and a one-time nonce) is kept, in the seller's session. The code
  itself is never stored or logged. Comparison is constant-time. A right code is used up at once.
- Five wrong tries kill that code. Across all codes, a seller can be sent 12 codes and make 15 wrong tries an hour;
  these are counted in the audit log, so clearing cookies or opening a new session does not reset them.
"""
import hashlib
import hmac
import math
import re
import secrets
import time
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.emailing import send_branded_email
from audit.models import AuditLog
from audit.services import log_event

SESSION_KEY = 'onboarding_code'
DECLARED_KEY = 'onboarding_declared'
CODE_LIFETIME = 30
MAX_TRIES = 5
HOURLY_CODES = 12
HOURLY_WRONG = 15
SENT, WRONG = 'SELLER_SUBMIT_CODE_SENT', 'SELLER_CODE_WRONG'


class CodeExpired(ValidationError):
    """There is no live code: it timed out, was used up by wrong tries, or was never sent."""


def _now():
    return time.time()


def _hash(user, code, nonce):
    return hmac.new(settings.SECRET_KEY.encode(), f'{user.pk}:{nonce}:{code}'.encode(), hashlib.sha256).hexdigest()


def _count_last_hour(user, action):
    return AuditLog.objects.filter(action=action, target_app_label='accounts', target_model='user',
                                   target_id=str(user.pk), created_at__gte=timezone.now() - timedelta(hours=1)).count()


def record_declaration(request):
    request.session[DECLARED_KEY] = True


def declaration_recorded(request):
    return bool(request.session.get(DECLARED_KEY))


def seconds_left(request):
    """Whole seconds the live code still has (0 if there is none)."""
    state = request.session.get(SESSION_KEY)
    return max(0, math.ceil(state['exp'] - _now())) if state else 0


def has_live_code(request):
    return seconds_left(request) > 0


def send_code(request, user):
    """Email a fresh code, replacing any earlier one. Refused while a live code exists, and past the hourly cap."""
    left = seconds_left(request)
    if left:
        raise ValidationError(f'A code was just sent. A new one can be sent in {left} seconds.')
    if _count_last_hour(user, SENT) >= HOURLY_CODES:
        raise ValidationError('Too many codes were sent in the last hour. Please try again later, or write to support@graamfactory.com.')
    code, nonce = f'{secrets.randbelow(10**6):06d}', secrets.token_hex(8)
    request.session[SESSION_KEY] = {'h': _hash(user, code, nonce), 'n': nonce, 'exp': _now() + CODE_LIFETIME, 'tries': 0}
    try:
        send_branded_email(
            user.email, 'Your Graam Factory confirmation code', name=user.first_name,
            heading='Your confirmation code',
            lines=['Enter this code to send your seller application to the Graam Factory team.',
                   f'It works for {CODE_LIFETIME} seconds. If it runs out, we send you a new one, and only the newest code works.'],
            code=code, code_note='Your code to send your seller application is', code_caption='Your confirmation code',
            code_hint=f'Valid for {CODE_LIFETIME} seconds',
            note='If you did not ask for this code, ignore this message. Nobody can use it without your signed-in session.',
            preheader=f'Your code is {code}. It works for {CODE_LIFETIME} seconds.')
    except Exception:
        request.session.pop(SESSION_KEY, None)
        raise ValidationError('We could not send the email just now. Please try again in a moment.')
    log_event(actor=user, action=SENT, app_label='accounts', model='user', object_id=user.pk, request=request)


def check_code(request, user, code):
    """Raise ValidationError unless `code` is the live code for this person. CodeExpired means: send a new one."""
    code = (code or '').strip()
    if _count_last_hour(user, WRONG) >= HOURLY_WRONG:
        raise ValidationError('Too many wrong codes in the last hour. Please try again later, or write to support@graamfactory.com.')
    if not re.fullmatch(r'\d{6}', code):
        raise ValidationError('Enter the 6 digits from the email.')
    state = request.session.get(SESSION_KEY)
    if not state or _now() > state['exp']:
        request.session.pop(SESSION_KEY, None)
        raise CodeExpired('That code has run out.')
    if state['tries'] >= MAX_TRIES:
        request.session.pop(SESSION_KEY, None)
        raise CodeExpired('That code had too many wrong tries.')
    if not hmac.compare_digest(state['h'], _hash(user, code, state['n'])):
        state['tries'] += 1
        request.session[SESSION_KEY] = state
        log_event(actor=user, action=WRONG, app_label='accounts', model='user', object_id=user.pk, request=request)
        raise ValidationError('That code is not right. Check the newest email and try again.')
    request.session.pop(SESSION_KEY, None)         # used up at once
    request.session.pop(DECLARED_KEY, None)
