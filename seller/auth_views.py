"""Seller sign-up with email, email confirmation, forgot password, reset, and the bell. Rules: accounts.seller_auth."""
from django.contrib.auth import password_validation
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.utils import timezone
from django_hosts.resolvers import reverse

from accounts import seller_auth
from accounts.google_oauth import login_start_url
from accounts.models import Notification
from master import throttle

from .access import seller_required

SIGNUP_SCOPE, FORGOT_SCOPE = 'seller-signup', 'seller-forgot'
TOO_MANY = 'Too many tries. Please wait 15 minutes, then try again.'


def _google_url():
    return login_start_url('seller', fallback=reverse('accounts:google_login_start', host='www'))


def signup_view(request):
    """Create a seller account with a name, an email and a password. The reply is the same for every email."""
    if request.user.is_authenticated:
        return redirect(reverse('index', host='seller'))
    context = {'google_login_url': _google_url(), 'name': '', 'email': '', 'error': ''}
    if request.method == 'POST':
        name, email = request.POST.get('name', ''), request.POST.get('email', '')
        context.update(name=name, email=email)
        if throttle.is_locked(request, email, SIGNUP_SCOPE):
            context['error'] = TOO_MANY
        else:
            throttle.record_failure(request, email, SIGNUP_SCOPE)    # counts every try, good or bad
            try:
                seller_auth.sign_up_with_email(name=name, email=email, password=request.POST.get('password', ''),
                                               request=request)
                return render(request, 'seller/auth/check_email.html', {'email': email.strip()})
            except ValidationError as error:
                context['error'] = ' '.join(error.messages)
    return render(request, 'seller/auth/signup.html', context)


def verify_email_view(request, token):
    try:
        seller_auth.confirm_email(token, request=request)
    except seller_auth.LinkInvalid as error:
        return render(request, 'seller/auth/verified.html', {'ok': False, 'error': ' '.join(error.messages)}, status=400)
    return render(request, 'seller/auth/verified.html', {'ok': True})


def forgot_password_view(request):
    """Ask for a reset link. The reply is word for word the same whether or not the email has an account."""
    if request.method == 'POST':
        email = request.POST.get('email', '')
        if not throttle.is_locked(request, email, FORGOT_SCOPE):
            throttle.record_failure(request, email, FORGOT_SCOPE)
            seller_auth.request_password_reset(email, request=request)
        return render(request, 'seller/auth/forgot_sent.html')
    return render(request, 'seller/auth/forgot.html')


def reset_password_view(request, uidb64, token):
    try:
        seller_auth.user_for_reset(uidb64, token)
    except seller_auth.LinkInvalid as error:
        return render(request, 'seller/auth/reset.html', {'invalid': ' '.join(error.messages)}, status=400)
    context = {'error': '', 'rules': password_validation.password_validators_help_texts()}
    if request.method == 'POST':
        try:
            seller_auth.reset_password(uidb64, token, request.POST.get('password', ''),
                                       request.POST.get('password2', ''), request=request)
            return render(request, 'seller/auth/reset_done.html')
        except seller_auth.LinkInvalid as error:
            return render(request, 'seller/auth/reset.html', {'invalid': ' '.join(error.messages)}, status=400)
        except ValidationError as error:
            context['error'] = ' '.join(error.messages)
    return render(request, 'seller/auth/reset.html', context)


@seller_required
def notifications_view(request):
    """What is under the bell. Opening the page marks everything as read."""
    items = list(Notification.objects.filter(user=request.user)[:50])
    fresh = {n.pk for n in items if n.read_at is None}
    Notification.objects.filter(pk__in=fresh).update(read_at=timezone.now())
    for item in items:
        item.is_new = item.pk in fresh
    return render(request, 'seller/notifications.html', {
        'page_title': 'Notifications', 'active_nav': 'notifications', 'items': items})
