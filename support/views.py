from django.shortcuts import render

from accounts.permissions import SUPPORT_AGENT, SUPPORT_MANAGER, role_required
from accounts.views import portal_index, staff_login_view

ALLOWED_ROLES = (SUPPORT_AGENT, SUPPORT_MANAGER)


def index_view(request):
    return portal_index(request, 'support')


def login_view(request):
    return staff_login_view(request, ALLOWED_ROLES, 'support/login.html', 'support')


@role_required(*ALLOWED_ROLES)
def dashboard_view(request):
    return render(request, 'support/dashboard.html')
