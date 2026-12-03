from django.shortcuts import redirect, render
from django_hosts.resolvers import reverse

from accounts.google_oauth import login_start_url
from accounts.redirects import get_post_login_redirect


def home(request):
    return render(request, 'main/home.html')


def login_view(request):
    if request.user.is_authenticated:
        return redirect(get_post_login_redirect(request.user, 'www'))
    google_login_url = login_start_url('customer', fallback=reverse('accounts:google_login_start', host='www'))
    return render(request, 'main/login.html', {'google_login_url': google_login_url})


def about(request):
    return render(request, 'main/about.html')


def support(request):
    return render(request, 'main/support.html')


def terms(request):
    return render(request, 'main/terms.html', {'page_title': 'Terms & Conditions'})


def privacy(request):
    return render(request, 'main/privacy.html', {'page_title': 'Privacy Policy'})


def delivery_policy(request):
    return render(request, 'main/delivery_policy.html', {'page_title': 'Delivery Policy'})


def payment_policy(request):
    return render(request, 'main/payment_policy.html', {'page_title': 'Payment Policy'})
