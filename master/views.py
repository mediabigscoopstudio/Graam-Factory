from django.shortcuts import render

from accounts.permissions import ADMIN, SUPER_ADMIN, role_required
from accounts.views import portal_index, staff_login_view

ALLOWED_ROLES = (ADMIN, SUPER_ADMIN)


def index_view(request):
    return portal_index(request, 'master')


def login_view(request):
    return staff_login_view(request, ALLOWED_ROLES, 'master/login.html', 'master')


@role_required(*ALLOWED_ROLES)
def dashboard_view(request):
    return render(request, 'master/dashboard.html')
