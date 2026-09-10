from django.shortcuts import redirect, render
from django_hosts.resolvers import reverse

from accounts.permissions import SELLER, role_required
from accounts.redirects import get_post_login_redirect
from accounts.views import portal_index


def index_view(request):
    return portal_index(request, 'seller')


def login_view(request):
    if request.user.is_authenticated:
        return redirect(get_post_login_redirect(request.user, 'seller'))
    google_login_url = reverse('accounts:google_login_start', host='www') + '?intent=seller'
    return render(request, 'seller/login.html', {'google_login_url': google_login_url})


@role_required(SELLER)
def dashboard_view(request):
    if not request.user.seller_profile.onboarding_complete:
        return redirect(reverse('onboarding', host='seller'))
    return render(request, 'seller/dashboard.html')


@role_required(SELLER)
def onboarding_view(request):
    return render(request, 'seller/onboarding.html')
