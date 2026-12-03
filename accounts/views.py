from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.forms import AuthenticationForm
from django.shortcuts import redirect, render
from django.utils import timezone
from django_hosts.resolvers import reverse

from .google_oauth import GoogleOAuthError, build_authorization_url, exchange_code_for_identity
from .models import CustomerProfile, SellerProfile, User
from .redirects import get_post_login_redirect

VALID_INTENTS = {'customer', 'seller'}


def _login_url_for(host_name):
    return reverse('login', host=host_name)


def google_login_start(request):
    intent = request.GET.get('intent')
    if intent not in VALID_INTENTS:
        messages.error(request, 'Invalid login request.')
        return redirect(_login_url_for('www'))

    try:
        authorization_url, state = build_authorization_url()
    except GoogleOAuthError:
        messages.error(request, 'Google sign-in is temporarily unavailable. Please try again later.')
        return redirect(_login_url_for('www' if intent == 'customer' else 'seller'))

    request.session['oauth_state'] = state
    request.session['oauth_intent'] = intent
    return redirect(authorization_url)


def google_login_callback(request):
    intent = request.session.pop('oauth_intent', None)
    expected_state = request.session.pop('oauth_state', None)
    login_host = 'seller' if intent == 'seller' else 'www'

    if 'error' in request.GET:
        # e.g. the user cancelled the Google consent screen.
        messages.info(request, 'Google sign-in was cancelled.')
        return redirect(_login_url_for(login_host))

    state = request.GET.get('state')
    code = request.GET.get('code')
    if intent not in VALID_INTENTS or not state or state != expected_state or not code:
        messages.error(request, 'Your sign-in session expired or was invalid. Please try again.')
        return redirect(_login_url_for(login_host))

    try:
        identity = exchange_code_for_identity(code)
    except GoogleOAuthError:
        messages.error(request, 'Google sign-in failed. Please try again.')
        return redirect(_login_url_for(login_host))

    if not identity['email'] or not identity['email_verified']:
        messages.error(request, 'Your Google account email must be verified to sign in.')
        return redirect(_login_url_for(login_host))

    user = User.objects.filter(email__iexact=identity['email']).first()
    is_new = user is None
    if user is None:
        user = User.objects.create_user(
            email=identity['email'],
            first_name=identity['first_name'],
            last_name=identity['last_name'],
            google_sub=identity['sub'],
            avatar_url=identity['picture'],
            email_verified=True,
        )
    else:
        user.google_sub = user.google_sub or identity['sub']
        user.avatar_url = identity['picture'] or user.avatar_url
        user.email_verified = True

    if not user.is_active:
        messages.error(request, 'This account has been suspended.')
        return redirect(_login_url_for(login_host))

    if intent == 'customer' and not user.is_customer:
        CustomerProfile.objects.create(user=user)
    if intent == 'seller' and not user.is_seller:
        SellerProfile.objects.create(user=user)

    user.last_login_at = timezone.now()
    user.save()

    login(request, user, backend='django.contrib.auth.backends.ModelBackend')

    name = user.first_name or 'there'
    if is_new:
        messages.success(request, f'Welcome to Graam Factory, {name}! ' + (
            "Let's set up your seller profile." if intent == 'seller' else 'Glad to have you here.'))
    else:
        messages.success(request, f'Welcome back, {name}!')

    target_host = 'seller' if intent == 'seller' else 'www'
    return redirect(get_post_login_redirect(user, target_host))


def staff_login_view(request, allowed_roles, template_name, host_name, dashboard_url_name='dashboard'):
    if request.user.is_authenticated:
        return redirect(get_post_login_redirect(request.user, host_name))

    form = AuthenticationForm(request, data=request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.get_user()
        if user.staff_role not in allowed_roles:
            messages.error(request, 'You do not have access to this portal.')
        else:
            login(request, user)
            return redirect(reverse(dashboard_url_name, host=host_name))

    return render(request, template_name, {'form': form})


def logout_view(request):
    host_name = request.host.name if hasattr(request, 'host') else 'www'
    logout(request)
    return redirect(_login_url_for(host_name))


def unauthorized_view(request):
    return render(request, 'accounts/unauthorized.html', status=200)


def portal_index(request, host_name):
    if request.user.is_authenticated:
        return redirect(get_post_login_redirect(request.user, host_name))
    return redirect(reverse('login', host=host_name))
