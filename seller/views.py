from django.shortcuts import redirect, render
from django_hosts.resolvers import reverse

from django.db.models import Count

from catalogue import constants as c
from catalogue.models import Product
from accounts.redirects import get_post_login_redirect
from accounts.views import portal_index

from .access import seller_required
from .selectors import latest_reason
from .services import profile_gaps


def index_view(request):
    return portal_index(request, 'seller')


def login_view(request):
    if request.user.is_authenticated:
        return redirect(get_post_login_redirect(request.user, 'seller'))
    google_login_url = reverse('accounts:google_login_start', host='www') + '?intent=seller'
    return render(request, 'seller/login.html', {'google_login_url': google_login_url})


@seller_required
def dashboard_view(request):
    seller = request.seller
    if not seller.onboarding_complete:
        return redirect(reverse('onboarding', host='seller'))
    products = Product.objects.filter(seller=seller)
    counts = dict(products.values_list('status').annotate(n=Count('pk')))
    return render(request, 'seller/dashboard.html', {
        'page_title': 'Dashboard', 'active_nav': 'dashboard', 'seller': seller, 'counts': counts,
        'gaps': profile_gaps(seller),
        'status_reason': latest_reason(seller, statuses=['NEEDS_INFO', 'REJECTED', 'SUSPENDED'], key='approval_status'),
        'waiting': counts.get(c.PRODUCT_SUBMITTED, 0), 'sent_back': counts.get(c.PRODUCT_NEEDS_CHANGES, 0),
        'ready': counts.get(c.PRODUCT_APPROVED, 0), 'live': counts.get(c.PRODUCT_LIVE, 0),
    })
