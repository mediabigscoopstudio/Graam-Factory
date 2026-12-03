from django.shortcuts import redirect, render
from django.urls import reverse as django_reverse
from django_hosts.resolvers import reverse

from django.contrib.auth import authenticate, login
from django.db.models import Count
from django.utils import timezone

from catalogue import constants as c
from catalogue.models import Product
from accounts.redirects import get_post_login_redirect
from accounts.google_oauth import login_start_url
from accounts.views import portal_index
from master import throttle

from .access import seller_required
from .selectors import latest_reason
from accounts.models import SellerProfile

from . import services
from .models import SellerCategory
from .services import profile_gaps


def index_view(request):
    return portal_index(request, 'seller')


SELLER_LOGIN_SCOPE = 'seller-login'
BAD_LOGIN = ('That email and password do not match a seller account. '
             'If you joined with Google, use Continue with Google.')
LOCKED_LOGIN = 'Too many tries. Please wait 15 minutes, or use Continue with Google.'
UNCONFIRMED = ('Please confirm your email first: open the link we sent you. '
               'Lost it? Sign up again with the same email to get a new one.')


def login_view(request):
    """Seller sign-in: email and password, or Google. Wrong tries are counted per email and address, like master."""
    if request.user.is_authenticated:
        return redirect(get_post_login_redirect(request.user, 'seller'))
    google_login_url = login_start_url('seller', fallback=reverse('accounts:google_login_start', host='www'))
    context = {'google_login_url': google_login_url, 'email': '', 'error': '', 'step': 'choose'}
    if request.GET.get('step') == 'email':
        context['step'] = 'email'      # a link straight to the email form on a phone
    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip()
        password = request.POST.get('password') or ''
        context['email'] = email
        if throttle.is_locked(request, email, SELLER_LOGIN_SCOPE):
            context['error'] = LOCKED_LOGIN
        else:
            user = authenticate(request, username=email, password=password) if email and password else None
            pending_signup = (user is not None and not user.email_verified and not user.is_seller
                              and not user.is_customer and not user.staff_role)
            if pending_signup and user.is_active:      # right password, but the emailed link has not been used yet
                context['error'] = UNCONFIRMED
                context['step'] = 'email'
                return render(request, 'seller/login.html', context)
            if user is not None and user.is_active and user.is_seller:
                throttle.clear_failures(request, email, SELLER_LOGIN_SCOPE)
                user.last_login_at = timezone.now()
                user.save(update_fields=['last_login_at'])
                login(request, user, backend='django.contrib.auth.backends.ModelBackend')
                return redirect(get_post_login_redirect(user, 'seller'))
            throttle.record_failure(request, email, SELLER_LOGIN_SCOPE)
            context['error'] = BAD_LOGIN
        context['step'] = 'email'          # a wrong try keeps the person on the form, with the message
    return render(request, 'seller/login.html', context)


@seller_required
def dashboard_view(request):
    """Approved sellers see their numbers. Everyone else sees where they stand, and the rest of the menu is faded."""
    seller = request.seller
    status = seller.approval_status
    if status == SellerProfile.APPROVAL_DRAFT:
        return redirect(django_reverse('onboarding'))
    if services.information_requests(seller)['open']:
        return redirect(django_reverse('update_info'))
    base = {'page_title': 'Dashboard', 'active_nav': 'dashboard', 'seller': seller,
            'status_reason': latest_reason(seller, statuses=['NEEDS_INFO', 'REJECTED', 'SUSPENDED'],
                                           key='approval_status')}
    if status in (SellerProfile.APPROVAL_DOCS_SUBMITTED, SellerProfile.APPROVAL_UNDER_REVIEW):
        return render(request, 'seller/waiting.html', base | {
            'applications': SellerCategory.objects.filter(seller=seller).select_related('category')})
    if status != SellerProfile.APPROVAL_APPROVED:
        return render(request, 'seller/blocked.html', base | {'can_reopen': status == SellerProfile.APPROVAL_REJECTED})
    products = Product.objects.filter(seller=seller)
    counts = dict(products.values_list('status').annotate(n=Count('pk')))
    return render(request, 'seller/dashboard.html', base | {
        'counts': counts, 'gaps': profile_gaps(seller),
        'waiting': counts.get(c.PRODUCT_SUBMITTED, 0), 'sent_back': counts.get(c.PRODUCT_NEEDS_CHANGES, 0),
        'ready': counts.get(c.PRODUCT_APPROVED, 0), 'live': counts.get(c.PRODUCT_LIVE, 0),
    })
