from django.contrib.auth import authenticate, login, logout
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST
from django.urls import reverse as reverse_url
from django_hosts.resolvers import reverse

from accounts.permissions import MASTER_SESSION_KEY, is_master_session, is_master_user
from accounts.views import portal_index
from audit.services import log_event
from master.templatetags.gf_ui import age

from . import selectors
from .access import master_required
from .throttle import clear_failures, is_locked, record_failure

GENERIC_LOGIN_FAILURE = 'Email or password is incorrect.'
LOCKED_MESSAGE = 'Too many failed attempts. Wait 15 minutes and try again.'


def _master_dashboard_url():
    return reverse('dashboard', host='master')


def _login_page(request, email='', error=None):
    return render(request, 'master/login.html', {'email': email, 'error': error})


def index_view(request):
    return portal_index(request, 'master')


def admin_login_redirect(request):
    """Django admin's own login page must not be a second, unthrottled login path."""
    return redirect(reverse('login', host='master'))


def login_view(request):
    if is_master_session(request):
        return redirect(_master_dashboard_url())

    if request.method != 'POST':
        return _login_page(request)

    email = request.POST.get('username', '').strip()
    password = request.POST.get('password', '')

    if is_locked(request, email):
        log_event(
            actor=None,
            action='MASTER_LOGIN_LOCKED',
            app_label='accounts',
            model='user',
            object_id='unknown',
            request=request,
        )
        return _login_page(request, email, LOCKED_MESSAGE)

    user = authenticate(request, username=email, password=password)
    if user is not None and is_master_user(user):
        clear_failures(request, email)
        login(request, user, backend='django.contrib.auth.backends.ModelBackend')
        request.session[MASTER_SESSION_KEY] = user.pk
        log_event(
            actor=user,
            action='MASTER_LOGIN_SUCCESS',
            app_label='accounts',
            model='user',
            object_id=user.pk,
            request=request,
        )
        return redirect(_master_dashboard_url())

    # Same message for a wrong password, an unknown email, an inactive account and a
    # valid login by someone who is not a superuser. The reason goes to the audit log only.
    record_failure(request, email)
    reason = 'not_master' if user is not None else 'bad_credentials'
    log_event(
        actor=user,
        action='MASTER_LOGIN_FAILED',
        app_label='accounts',
        model='user',
        object_id=user.pk if user is not None else 'unknown',
        note=reason,
        request=request,
    )
    return _login_page(request, email, GENERIC_LOGIN_FAILURE)


@require_POST
def logout_view(request):
    if request.user.is_authenticated:
        log_event(
            actor=request.user,
            action='MASTER_LOGOUT',
            app_label='accounts',
            model='user',
            object_id=request.user.pk,
            request=request,
        )
    logout(request)
    return redirect(reverse('login', host='master'))


@master_required
def dashboard_view(request):
    data = selectors.overview_context()
    sellers_url = reverse_url('sellers_list')
    products_url = reverse_url('products_list')
    data['status_cards'] = [
        {'label': label, 'count': count, 'href': f'{sellers_url}?status={code}'}
        for code, label, count in data.pop('sellers_by_status')
    ]
    data['waiting_href'] = f'{sellers_url}?queue=waiting'
    data['products_href'] = f'{products_url}?status=SUBMITTED'
    data['suspended_href'] = f'{sellers_url}?status=SUSPENDED'
    data['waiting_hint'] = _oldest_hint(data['waiting_sellers_oldest'])
    data['products_hint'] = _oldest_hint(data['waiting_products_oldest'])
    data['page_title'] = 'Overview'
    data['active_nav'] = 'overview'
    return render(request, 'master/overview.html', data)


def _oldest_hint(moment):
    if moment is None:
        return 'Nothing waiting'
    return 'Oldest waiting ' + age(moment)


@master_required
def ui_index_view(request):
    context = {
        'page_title': 'Component library',
        'active_nav': 'ui',
        'sample_statuses': [
            ('DRAFT', 'Draft'),
            ('DOCS_SUBMITTED', 'Documents submitted'),
            ('UNDER_REVIEW', 'Under review'),
            ('NEEDS_INFO', 'Needs information'),
            ('APPROVED', 'Approved'),
            ('REJECTED', 'Rejected'),
            ('SUSPENDED', 'Suspended'),
        ],
    }
    return render(request, 'master/ui_index.html', context)
