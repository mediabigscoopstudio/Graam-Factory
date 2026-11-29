"""Deterministic post-login destinations, per the Phase 1 redirect matrix."""
from django_hosts.resolvers import reverse

from .models import SellerProfile
from .permissions import SUPPORT_AGENT, SUPPORT_MANAGER, is_master_user


def get_post_login_redirect(user, host_name):
    if host_name == 'www':
        if user.is_customer:
            return reverse('home', host='www')
        return reverse('unauthorized', host='www')

    if host_name == 'seller':
        if not user.is_seller:
            return reverse('unauthorized', host='seller')
        if user.seller_profile.approval_status == SellerProfile.APPROVAL_APPROVED:
            return reverse('dashboard', host='seller')
        return reverse('onboarding', host='seller')

    if host_name == 'support':
        if user.staff_role in (SUPPORT_AGENT, SUPPORT_MANAGER):
            return reverse('dashboard', host='support')
        return reverse('unauthorized', host='support')

    if host_name == 'master':
        if is_master_user(user):
            return reverse('dashboard', host='master')
        return reverse('unauthorized', host='master')

    return reverse('unauthorized', host='www')
