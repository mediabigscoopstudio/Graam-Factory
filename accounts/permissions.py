"""Server-side role checks. Never rely on frontend visibility for security."""
from functools import wraps

from django.core.exceptions import PermissionDenied

CUSTOMER = 'CUSTOMER'
SELLER = 'SELLER'
SUPPORT_AGENT = 'SUPPORT_AGENT'
SUPPORT_MANAGER = 'SUPPORT_MANAGER'
ADMIN = 'ADMIN'
SUPER_ADMIN = 'SUPER_ADMIN'

STAFF_ROLES = {SUPPORT_AGENT, SUPPORT_MANAGER, ADMIN, SUPER_ADMIN}


def user_roles(user):
    """All roles the given user currently holds."""
    if not user.is_authenticated:
        return set()
    roles = set()
    if user.is_customer:
        roles.add(CUSTOMER)
    if user.is_seller:
        roles.add(SELLER)
    if user.staff_role:
        roles.add(user.staff_role)
    return roles


# Set in the session only by the master email-and-password login. A session created any other
# way (for example by Google sign-in on another host, which can share a cookie domain in
# production) does not carry this key, so it cannot open the master dashboard.
MASTER_SESSION_KEY = 'master_password_login_user_id'


def is_master_session(request):
    """True if the request's user is a master user AND signed in through the master password login."""
    return is_master_user(request.user) and request.session.get(MASTER_SESSION_KEY) == request.user.pk


def is_master_user(user):
    """The master dashboard is for superusers with the SUPER_ADMIN staff role. Nothing else.

    This is the single definition. Middleware, decorators, admin and login all call it.
    """
    return bool(
        user.is_authenticated
        and user.is_active
        and user.is_superuser
        and user.staff_role == SUPER_ADMIN
    )


def has_role(user, *roles):
    if not user.is_authenticated or not user.is_active:
        return False
    return bool(user_roles(user) & set(roles))


def role_required(*roles):
    """View decorator: 403s unless request.user holds one of the given roles."""

    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if not has_role(request.user, *roles):
                raise PermissionDenied
            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator


class RoleRequiredMixin:
    """CBV mixin: 403s unless request.user holds one of `required_roles`."""

    required_roles = ()

    def dispatch(self, request, *args, **kwargs):
        if not has_role(request.user, *self.required_roles):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)
