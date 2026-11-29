"""Superuser-only access for the master dashboard.

Two layers enforce this, and both call accounts.permissions.is_master_user:
the PortalAccessMiddleware (for every master URL) and the `master_required`
decorator / `MasterRequiredMixin` on every master view. Neither relies on the other.
"""
from functools import wraps

from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django_hosts.resolvers import reverse

from accounts.permissions import is_master_session, is_master_user


def _login_redirect():
    return redirect(reverse('login', host='master'))


def master_required(view_func):
    """Anonymous users go to the master login. Signed-in non-superusers get a 403."""

    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not is_master_session(request):
            if not request.user.is_authenticated or is_master_user(request.user):
                return _login_redirect()
            raise PermissionDenied
        return view_func(request, *args, **kwargs)

    return wrapped


class MasterRequiredMixin:
    """Class-based equivalent of master_required."""

    def dispatch(self, request, *args, **kwargs):
        if not is_master_session(request):
            if not request.user.is_authenticated or is_master_user(request.user):
                return _login_redirect()
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)
